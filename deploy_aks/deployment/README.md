# Deploy the AOD DaemonSet on AKS

You deploy the DaemonSet; Kubernetes runs one AOD collector pod on each eligible
Linux/amd64 node. The collector boots its own systemd with AOD stopped.
Nothing is installed on the node.

> **Known limitation: keep `trace-cmd` disabled on AKS.** It changes the
> node's shared kernel tracer. Unexpected collector termination can leave
> tracing active after the pod is gone. Even a graceful shutdown may leave
> the trace buffer size changed. NFS anomaly detection, quick diagnostics
> and optional `tcpdump` packet capture do not require `trace-cmd`.

**Before you start:** Get the `deployment/` folder from your AOD maintainer.
It contains [kustomization.yaml](kustomization.yaml),
[daemonset.yaml](daemonset.yaml), and [config.yaml](config.yaml). No repo
clone is needed. Your AKS nodes must be able to pull the image from ACR.

### 1. Open the deployment folder and set your values

On your workstation or in Azure Cloud Shell, open Bash in the directory
containing the supplied `deployment/` folder. Use the same terminal throughout.
For `CTX`, use the **NAME** shown by `kubectl config get-contexts` for your
target cluster. For `NS`, use the namespace your cluster admin approved for
privileged pods, host networking, and node mounts.

```sh
cd deployment  # Go to the folder containing kustomization.yaml, daemonset.yaml, and config.yaml.
CTX="YOUR_CONTEXT_NAME"       # Copy NAME from kubectl config get-contexts
NS="YOUR_APPROVED_NAMESPACE"  # Use the name agreed with your cluster admin
```

If you're setting up a **new** namespace, an authorized admin creates it once
with `kubectl --context "$CTX" create namespace "$NS"`. Skip this for an existing namespace.

### 2. Deploy from this folder

```sh
kubectl --context "$CTX" -n "$NS" apply -k .
```

`-k .` tells `kubectl` to follow `kustomization.yaml` in the current folder.
It applies the **ConfigMap** and **DaemonSet** in `"$NS"`, not the Markdown
files. The DaemonSet controller creates the collector pods in that namespace.

### 3. Verify the result

```sh
kubectl --context "$CTX" -n "$NS" rollout status ds/aodv2 --timeout=5m
kubectl --context "$CTX" -n "$NS" get pods -l app.kubernetes.io/name=aodv2 -o wide
```

Expect one Ready collector pod per intended node; the `NODE` column shows
where each runs. This verifies rollout, not that AOD is collecting. To start
the packaged service in one collector for the lifetime of that container:

```sh
POD="YOUR_COLLECTOR_POD"
kubectl --context "$CTX" -n "$NS" exec "$POD" -c collector -- systemctl start aodv2
```

Diagnostics stay on the collecting node; nothing is uploaded.
To check for detections and see whether collection finished, follow
[Detect an anomaly](detect_anomalies.md).

### Optional: roll out a newly published image

Publishing a new `:latest` image does not restart running collectors, and
reapplying unchanged YAML does not trigger a rollout. New or restarted pods
pick up the current tag, so nodes can run different builds. To update the
existing collectors now, run:

```sh
kubectl --context "$CTX" -n "$NS" rollout restart ds/aodv2
kubectl --context "$CTX" -n "$NS" rollout status ds/aodv2 --timeout=5m
```
