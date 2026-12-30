# Build the AKS collector image on Azure Linux 4

An alternative to the [Ubuntu image](../image/README.md). It installs the AOD
RPM on Microsoft's `azurelinux/core:4` base image and shares the Ubuntu
image's [entrypoint](../image/entrypoint.sh) and [deployment](../deployment/README.md).
The image runs on the node's kernel, so the nodes do not need Azure Linux 4.

> [!NOTE]
> Startup, start, stop, snapshot and shutdown were tested outside AKS. Test it
> on AKS, including NFS events, before using it.

## 1. Build the RPM on Azure Linux 4

From the repository root, on Linux with Docker:

```bash
git submodule update --init
docker run --rm -v "$PWD:/src" -w /src mcr.microsoft.com/azurelinux/core:4 bash -ec '
  dnf install -y rpm-build make gcc glibc-devel clang bpftool libbpf-devel \
    elfutils-libelf-devel zlib-devel systemd-rpm-macros tar gzip findutils binutils
  make rpm LIBS="-lbpf -lz -lelf -lrt"'
sha256sum -c rpms/sha256sums.txt
```

Keep exactly one `aodv2-*.azl4.x86_64.rpm` in `rpms/`.

## 2. Build the image

With Docker:

```bash
docker build --pull --platform linux/amd64 \
  -f deploy_aks/image-azurelinux4/Dockerfile -t aodv2:dev-azl4 .
```

Or in your Azure Container Registry, without a local Docker daemon:

```bash
(
  set -eu
  ACR=YOUR_ACR_NAME
  context=$(mktemp -d)
  trap 'rm -rf "$context"' EXIT
  cp --parents deploy_aks/image-azurelinux4/{Dockerfile,Dockerfile.dockerignore} \
    deploy_aks/image/entrypoint.sh rpms/aodv2-*.azl4.x86_64.rpm "$context/"
  az acr build --registry "$ACR" --platform linux/amd64 --image 'aodv2:dev-azl4-{{.Run.ID}}' \
    --file deploy_aks/image-azurelinux4/Dockerfile "$context"
)
```

Set the resulting tag in [kustomization.yaml](../deployment/kustomization.yaml).

## Differences from the Ubuntu image

| | Ubuntu 24.04 | Azure Linux 4 |
|---|---|---|
| Package | DEB | RPM |
| AOD after installing | Enabled, so the Dockerfile disables it | Already disabled |
| Downloaded packages | Removed automatically | Removed with `dnf clean all` |
