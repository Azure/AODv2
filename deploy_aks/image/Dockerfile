FROM ubuntu:24.04

ENV PYTHONDONTWRITEBYTECODE=1

COPY debs/aodv2_*_amd64.deb /tmp/aodv2.deb
RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        /tmp/aodv2.deb iproute2 mount util-linux tcpdump trace-cmd && \
    rm -rf /var/lib/apt/lists/* /tmp/aodv2.deb

# The VM profile monitors more than NFS and writes to /var/log/aod.
# AKS mounts its own NFS-only profile that writes to /var/lib/aod.
RUN rm /etc/aodv2/config.yaml

COPY deploy_aks/image/entrypoint.sh /opt/aodv2/
WORKDIR /tmp
ENTRYPOINT ["/bin/sh", "/opt/aodv2/entrypoint.sh"]
