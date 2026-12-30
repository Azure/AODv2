# Build the AKS collector image

For an RPM-based image, see [Azure Linux 4](../image-azurelinux4/README.md).

The [Dockerfile](Dockerfile) installs an existing AODv2 amd64 DEB on Ubuntu
24.04. The container boots its own systemd and starts AOD if
[`AOD_SERVICE`](../deployment/design.md#how-aod-starts-and-stops) is `start`.
The image build neither compiles the tools nor deploys to AKS. See the
[image design](design.md) for runtime checks and required mounts.

## Prepare the package

From the repository root, on Ubuntu 24.04 amd64:

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
  build-essential clang debhelper dpkg-dev libbpf-dev libelf-dev \
  linux-tools-generic python3 zlib1g-dev
git submodule update --init
make deb BPFTOOL="$(find /usr/lib/linux-tools-* -name bpftool | sort -V | tail -n 1)"
sha256sum -c debs/sha256sums.txt
```

Keep exactly one `aodv2_*_amd64.deb` in `debs/`. If you use a DEB built
elsewhere, take it only from a trusted source: APT runs package scripts, and the
checksum does not verify who built it.

## Build and push directly with ACR

Use Bash on Linux with an Azure CLI login authorized to build in your private
Azure Container Registry. ACR Tasks supplies the builder; no Docker daemon,
separate VM or running AKS cluster is needed.

```bash
(
  set -eu
  ACR=YOUR_ACR_NAME
  context=$(mktemp -d)
  trap 'rm -rf "$context"' EXIT
  cp --parents deploy_aks/image/{Dockerfile,Dockerfile.dockerignore,entrypoint.sh} \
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
