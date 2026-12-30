#!/usr/bin/env bash
# Inspect deployed collectors without starting or stopping AOD.
set -euo pipefail

if [[ $# != 4 || ( $4 != idle && $4 != running ) ]]; then
    echo "Usage: bash check_image.sh CONTEXT NAMESPACE IMAGE idle|running" >&2
    exit 2
fi
context=${1:?}
namespace=${2:?}
image=${3:?}
state=$4

k() { kubectl --context "$context" -n "$namespace" "$@"; }

ds=$(k get ds/aodv2 -o json)
owner=$(jq -er '.metadata.uid' <<< "$ds")
expected=$(jq -er '.status.desiredNumberScheduled' <<< "$ds")
pods=$(k get pods -l app.kubernetes.io/name=aodv2 -o json |
    jq -er --arg owner "$owner" --arg image "$image" --argjson expected "$expected" '
        [.items[] | select(.metadata.deletionTimestamp == null)
         | select(any(.metadata.ownerReferences[]?; .controller and .uid == $owner))]
        | if $expected == 0 or length != $expected or (unique_by(.spec.nodeName) | length) != $expected
          then error("Expected one collector on each eligible node")
          else .[] end
        | if any(.spec.containers[]; .name == "collector" and .image == $image)
             and any(.status.containerStatuses[]?; .name == "collector" and .ready and .restartCount == 0)
          then .metadata.name else error("Check image, readiness and restarts for " + .metadata.name) end')

for pod in $pods; do
    echo "Checking $pod ($state)"
    if ! k exec -i "$pod" -c collector -- /bin/sh -es -- "$state" <<'SH'
test "$(cat /proc/1/comm)" = systemd
systemctl is-system-running
test "$(findmnt -n -T /sys/fs/cgroup -o FSTYPE)" = cgroup2
test -w /sys/fs/cgroup/cgroup.procs
test "$(findmnt -n -T /sys/fs/bpf -o FSTYPE)" = bpf
systemctl show aodv2.service -p ActiveState -p NRestarts
test "$(systemctl show aodv2.service -p NRestarts --value)" = 0
expected=inactive
if [ "$1" = running ]; then expected=active; fi
test "$(systemctl show aodv2.service -p ActiveState --value)" = "$expected"
SH
    then
        echo "$pod: image check failed; inspect collector logs and pod events" >&2
        exit 1
    fi
    echo "$pod: PASS"
done
