FROM mcr.microsoft.com/azurelinux/core:4

ENV PYTHONDONTWRITEBYTECODE=1

COPY rpms/aodv2-*.azl4.x86_64.rpm /tmp/aodv2.rpm

# Installing the RPM leaves AOD disabled, unlike the DEB.
RUN dnf install -y /tmp/aodv2.rpm && \
    dnf clean all && \
    rm -rf /tmp/* && \
    truncate -s 0 /etc/machine-id

# The packaged config is designed for VMs. AKS supplies its own.
RUN rm /etc/aodv2/config.yaml

# Shared with the Ubuntu image.
COPY deploy_aks/image/entrypoint.sh /

# SIGTERM re-executes systemd as PID 1; SIGRTMIN+3 requests an orderly halt.
STOPSIGNAL SIGRTMIN+3

ENTRYPOINT ["/entrypoint.sh"]
