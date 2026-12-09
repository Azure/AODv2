# Design: the AOD collector image for AKS

- **Image:** Each collector uses the same Linux/amd64 image recipe. The current build packages the NFS loaders.
- **Cluster settings:** The [deployment YAMLs](../deployment/) select nodes, host mounts, and diagnostic triggers.
- **Build commands:** See the [developer runbook](README.md).

## What is inside the image?

The tree shows the image contents, not Docker layers. Installed packages live in the Azure Linux filesystem.

```text
Container Image
│
├── Azure Linux base filesystem
├── Python runtime
├── Installed packages
│   ├── numpy, PyYAML, zstandard
│   ├── libbpf
│   ├── systemd (journalctl), util-linux (findmnt, mount)
│   ├── tcpdump
│   └── trace-cmd
│
├── /opt/aodv2/
│   ├── src/
│   │   ├── aod_entry.py, Controller.py, other runtime modules
│   │   ├── base/, handlers/
│   │   ├── utils/ (including the generated _deps.py)
│   │   └── bin/
│   │       ├── nfsslower
│   │       ├── nfsiosnoop
│   │       └── libringbuf_shim.so
│   ├── tools/
│   │   └── gen_deps.py
│   ├── pyproject.toml
│   └── entrypoint.sh
│
└── /tmp/ (initial working directory)
```

- **In the image:** `/opt/aodv2` holds the collector software; it is not installed on the node.
- **Outside the image:** Kubernetes supplies the customer config. Running probes, the kernel ring buffer, and diagnostic archives are runtime state.

## Build and publish

```mermaid
flowchart LR
    Inputs["AOD code + prebuilt NFS tools"] --> Build["Build on Azure Linux"]
    Build --> Check["Check dependencies and loaders"]
    Check -->|Pass| Publish["Publish collector as aodv2:latest"]
```

### 1. Which files can Docker copy?

From [Dockerfile.dockerignore](Dockerfile.dockerignore):

```text
**
!src/*.py
!src/base/*.py
!src/handlers/*.py
!src/utils/*.py
src/utils/_deps.py
!src/bin/nfsslower
!src/bin/nfsiosnoop
!src/bin/libringbuf_shim.so
!tools/gen_deps.py
!pyproject.toml
!deploy_aks/image/entrypoint.sh
```

- `**` excludes everything; `!` allows specific files back in. The customer config stays out.
- `src/utils/_deps.py` has no `!`: it excludes the local copy even though the previous rule allows Python utilities. The build generates a fresh one.

### 2. Start with Azure Linux and install the tools

From the [Dockerfile](Dockerfile), in build order:

```dockerfile
FROM mcr.microsoft.com/azurelinux/base/python:3.12
RUN tdnf -y --repoid=azurelinux-official-base install \
        python3-numpy PyYAML python3-zstandard systemd libbpf util-linux \
        tcpdump trace-cmd && tdnf clean all
```

- `FROM` follows the Azure Linux Python `3.12` tag. Rebuilding can pick up a newer base without changing Python minor versions.
- `tdnf` installs packages **in the image**, not on the node; their versions are not individually pinned.
- NumPy, PyYAML and zstandard handle events, config and compression. `systemd` supplies `journalctl`; `libbpf` supports the probes; `util-linux` supplies `findmnt` and `mount`.
- Installing `tcpdump` and `trace-cmd` makes them available. It does **not** start a recording.

### 3. Copy AOD into the image

```dockerfile
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/aodv2
COPY src/ src/
COPY tools/gen_deps.py tools/
COPY pyproject.toml .
COPY deploy_aks/image/entrypoint.sh .
```

- `ENV` stops Python writing `.pyc` files beside the source on the read-only container filesystem.
- Read `COPY` as **from the checkout to the image**. With this `WORKDIR`, `COPY src/ src/` puts `src/Controller.py` at `/opt/aodv2/src/Controller.py`. A destination of `.` means `/opt/aodv2/`.
- The same copy brings in the two NFS loaders and their reader library. Supply all three prebuilt from the expected monitoring-tools revision; Docker does not compile them.

### 4. Check that the packaged software can start

```dockerfile
RUN python3 tools/gen_deps.py \
    && PYTHONPATH=src python3 -c 'from utils.preflight import verify_runtime_deps; verify_runtime_deps(); import Controller' \
    && src/bin/nfsslower --help >/dev/null && src/bin/nfsiosnoop --help >/dev/null
```

- [gen_deps.py](../../tools/gen_deps.py) reads [pyproject.toml](../../pyproject.toml) and writes the expected versions to `src/utils/_deps.py`. The next command checks the installed versions and imports the controller.
- Each loader must run `--help` successfully. The `&&` chain stops the build on failure. Passing does **not** prove the probes can attach to an AKS kernel.

### 5. Set the command for container startup

```dockerfile
WORKDIR /tmp
ENTRYPOINT ["/bin/sh", "/opt/aodv2/entrypoint.sh"]
```

- **At build time:** Docker records the startup command in the image. It does not run the script or start AOD.
- **After you deploy the DaemonSet:** Kubernetes starts a collector container on each eligible node. Each time that container starts or restarts, `/bin/sh` runs [entrypoint.sh](entrypoint.sh) with `/tmp` as its working directory.

#### What does `entrypoint.sh` do when the container starts?

```sh
#!/bin/sh
set -eu
umask 077
```

- `set -eu` stops startup if a setup command fails or the script uses an unset variable. `umask 077` keeps newly created diagnostic files private to their owner; AOD inherits this setting.

```sh
# Fail closed if used outside the intended pod or pointed at a shared mount.
if [ "$$" -ne 1 ] || [ "$(findmnt -nr -M /sys/fs/bpf -o PROPAGATION)" != private ] ||
   [ "$(findmnt -nr -M /sys/fs/bpf -o FSTYPE)" = bpf ]; then
    echo "Expected PID 1 and a private emptyDir mount at /sys/fs/bpf" >&2
    exit 1
fi
```

- `$$` is the shell's process ID. It must be `1`, meaning the shell is the container's initial process.
- `findmnt` checks that `/sys/fs/bpf` is a private mount and isn't already a BPF filesystem. If any check fails, the script prints the reason to stderr and exits **before mounting anything**.

```sh
mount -t bpf -o nosuid,nodev,noexec bpf /sys/fs/bpf
exec python3 /opt/aodv2/src/aod_entry.py
```

- `mount` puts a BPF filesystem over the private directory so the NFS tools can pin the ring buffer there by name. The mount itself does **not** allocate the buffer.
- `exec` replaces the shell with [AOD](../../src/aod_entry.py). Python stays PID 1, receives container shutdown signals directly, checks its dependencies, and starts the controller.

## When to rebuild

- **Publish a new image** for changes to AOD code, native tools, installed packages, or the entrypoint.
- **Reapply the deployment without rebuilding** for changes to thresholds, retention, or node selection.
- **For node privileges and diagnostic data flow**, see the [AKS design](../design.md).
