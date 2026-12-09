FROM mcr.microsoft.com/azurelinux/base/python:3.12
RUN tdnf -y --repoid=azurelinux-official-base install \
        python3-numpy PyYAML python3-zstandard systemd libbpf util-linux \
        tcpdump trace-cmd && tdnf clean all
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/aodv2
COPY src/ src/
COPY tools/gen_deps.py tools/
COPY pyproject.toml .
COPY deploy_aks/image/entrypoint.sh .
RUN python3 tools/gen_deps.py \
    && PYTHONPATH=src python3 -c 'from utils.preflight import verify_runtime_deps; verify_runtime_deps(); import Controller' \
    && src/bin/nfsslower --help >/dev/null && src/bin/nfsiosnoop --help >/dev/null
WORKDIR /tmp
ENTRYPOINT ["/bin/sh", "/opt/aodv2/entrypoint.sh"]
