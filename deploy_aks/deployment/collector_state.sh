#!/bin/sh
set -eu

: "${NODE_NAME:?Missing Kubernetes node name}"

wait_for_systemd() {
    # postStart can run before the entrypoint has started systemd.
    if ! timeout 30s sh -c 'until systemctl is-system-running --quiet; do sleep 1; done'; then
        echo "$NODE_NAME: systemd was not ready within 30 seconds" >&2
        exit 1
    fi
}

read_state() {
    cd /etc/aodv2-state
    if [ -f "$NODE_NAME" ]; then
        state=$(cat "$NODE_NAME")
    elif [ -f default ]; then
        state=$(cat default)
    else
        state=idle
    fi
}

case "${1:-}" in
    startup)
        wait_for_systemd
        read_state
        ;;
    apply)
        # The manager has saved this request, but the mounted files can still be stale.
        state=${2:?Expected running or idle}
        ;;
    check)
        read_state
        ;;
    *) echo "Expected startup, check or apply" >&2; exit 1 ;;
esac

case "$state" in
    running)
        service_action=start
        expected_state=active
        ;;
    idle)
        service_action=stop
        expected_state=inactive
        ;;
    *)
        echo "Invalid state '$state' for $NODE_NAME: expected running or idle" >&2
        exit 1
        ;;
esac

if [ "$1" != check ]; then
    systemctl "$service_action" aodv2.service
fi

systemctl is-system-running --quiet
actual_state=$(systemctl show aodv2.service -p ActiveState --value)
if [ "$actual_state" != "$expected_state" ]; then
    echo "$NODE_NAME: expected $expected_state, found $actual_state" >&2
    exit 1
fi
