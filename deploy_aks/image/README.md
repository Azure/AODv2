# Build and publish the AKS collector image

Use this runbook to publish the AOD collector and give the cluster
administrator its `:latest` image reference. No AKS access is required.
See the [image design](design.md) for what gets packaged and why.

## 1. Prepare the inputs

Run the examples in one Bash session from the **AODv2 repository root**, not
from this folder. Use a trusted checkout, an approved Azure Container
Registry (ACR), and an Azure CLI login with permission to publish there.
Run the blocks in order. If a command fails, fix the error before continuing.

```bash
ACR=YOUR_ACR_NAME             # Azure resource name, not a URL
REGISTRY=$(az acr show --name "$ACR" --query loginServer -o tsv)

git ls-tree HEAD monitoring_tools
file src/bin/{nfsslower,nfsiosnoop,libringbuf_shim.so}
```

The three native files are **not tracked by Git**. `git ls-tree` shows the
monitoring-tools commit this checkout expects. If the files
are absent, obtain a matched set from a trusted Linux/amd64 build of that
commit and place them in `src/bin/`. The [`install-bins` target](../../Makefile)
is the repository's build-and-copy target for a prepared native build machine.
Before proceeding, check that `file` reports x86-64 ELF binaries (two
executables and one shared object). Architecture alone does not prove provenance.

## 2. Build and publish: choose **one** route

### A. ACR Build (no Docker on the developer machine)

Run this from the repository root. ACR builds **and pushes** `aodv2:latest`;
it does not deploy to AKS.

```bash
az acr build --registry "$ACR" --platform linux/amd64 \
  --image aodv2:latest --file deploy_aks/image/Dockerfile .
```

The final `.` is the build context: the directory that supplies the files for
the [Dockerfile](Dockerfile). Azure CLI 2.89.1 honors the adjacent
[Dockerfile.dockerignore](Dockerfile.dockerignore) when packaging the upload.
No temporary folder or manual tar command is needed. If using another CLI
version, confirm it honors these rules before uploading from the repo root.

### B. Local Docker/BuildKit

On a trusted Linux/amd64 builder with Docker, use the repository root (`.`)
as the context. The [Docker ignore rules](Dockerfile.dockerignore) limit
which files the recipe can copy. `--pull` checks the registry for the current
Azure Linux Python `3.12` base. Unlike route A, **you push separately**.

```bash
az acr login --name "$ACR" &&
docker build --pull --platform linux/amd64 -f deploy_aks/image/Dockerfile \
  -t "$REGISTRY/aodv2:latest" . &&
docker push "$REGISTRY/aodv2:latest"
```

## 3. Hand off the published image

After the build and push succeed, print the reference for the cluster administrator:

```bash
printf '%s/aodv2:latest\n' "$REGISTRY"
```

Use the published reference when [preparing the deployment
folder](../README.md#install-and-configure-cluster-administrator). Publishing
a new `:latest` does not restart running collectors; the cluster administrator
can [roll out the new image](../deployment/README.md#optional-roll-out-a-newly-published-image).
