FROM ubuntu:24.04

ENV PYTHONDONTWRITEBYTECODE=1

COPY debs/aodv2_*_amd64.deb /tmp/aodv2.deb

RUN apt-get update && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y \
        /tmp/aodv2.deb && \
    # Housekeeping: remove apt lists and temporary files
    # Ubuntu's image already does the same as apt-get clean after each install.
    rm -rf \
        /var/lib/apt/lists/* \
        /tmp/* && \
    truncate -s 0 /etc/machine-id

# The packaged config is designed for VMs. AKS supplies its own.
RUN rm /etc/aodv2/config.yaml

# Do not enable the aodv2 service on boot by default
RUN systemctl disable aodv2.service

COPY deploy_aks/image/entrypoint.sh /

# SIGTERM re-executes systemd as PID 1; SIGRTMIN+3 requests an orderly halt.
STOPSIGNAL SIGRTMIN+3

ENTRYPOINT ["/entrypoint.sh"]
