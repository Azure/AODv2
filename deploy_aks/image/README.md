# Build the AKS collector image

The [Dockerfile](Dockerfile) installs an existing AODv2 amd64 DEB on Ubuntu
24.04. The container always boots its own systemd with AOD stopped.
The [DaemonSet's postStart hook](../deployment/design.md#how-collectors-apply-saved-state)
starts AOD if requested.
The image build neither compiles the tools nor deploys to AKS. See the
[image design](design.md) for runtime checks and required mounts.

## Prepare the package

From the repository root, put the `ubuntu-24.04-amd64-deb` artifact from a
trusted [package build](../../.github/aod-build.yaml) in `debs/`. Use exactly
one `aodv2_*_amd64.deb` and its `sha256sums.txt`. The checksum checks integrity,
not the publisher's identity. Use only trusted inputs: APT runs package scripts.

Verify the downloaded artifact from the repository root:

```bash
(cd debs && sha256sum -c sha256sums.txt)
```

For a local `make deb` build, run `sha256sum -c debs/sha256sums.txt` instead:
Make writes paths relative to the repository root. Stop if verification fails.

## Build and push directly with ACR

Use Bash on Linux with an Azure CLI login authorized to build in your private
Azure Container Registry. ACR Tasks supplies the builder; no Docker daemon,
separate VM, Azure DevOps pipeline or running AKS cluster is needed.

```bash
(
  set -eu
  ACR=YOUR_ACR_NAME
  context=$(mktemp -d)
  trap 'rm -rf "$context"' EXIT
  cp --parents deploy_aks/image/{Dockerfile,Dockerfile.dockerignore,container.conf,entrypoint.sh} \
    debs/aodv2_*_amd64.deb "$context/"
  az acr build --registry "$ACR" --platform linux/amd64 \
    --image 'aodv2:dev-{{.Run.ID}}' --file deploy_aks/image/Dockerfile "$context"
)
```

ACR substitutes the run ID in the tag. Record the digest and share the full
`REGISTRY/aodv2:dev-RUN_ID` reference. Set `newName` and `newTag` in the
[deployment](../deployment/kustomization.yaml) before rollout. This build does
not move `latest` or change any running pods.

## Build locally without a registry push

**Local Docker:** From the repository root with the prepared `debs/` directory:

```bash
docker build --pull --platform linux/amd64 -f deploy_aks/image/Dockerfile \
  -t aodv2:dev-local .
```

Building the image does not exercise the entrypoint. Verify startup on an
isolated [AKS deployment](../deployment/README.md).
