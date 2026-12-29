#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "Usage: bash aod_manager.sh start|stop|status CONTEXT NAMESPACE [--node NAME]" >&2
    exit 2
}

case $# in
    3) ;;
    5) [[ $4 == --node && -n $5 ]] || usage ;;
    *) usage ;;
esac
action=$1
context=${2:?Missing context}
namespace=${3:?Missing namespace}
node=${5:-}
if [[ -n $node && ( $node == default || ! $node =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ) ]]; then
    echo "Expected a node name other than the reserved key 'default'" >&2
    exit 2
fi

case "$action" in
    start)  requested_state=running ;;
    stop)   requested_state=idle ;;
    status) ;;
    *)      usage ;;
esac

run_kubectl() {
    kubectl --context "$context" --namespace "$namespace" "$@"
}

save_state() {
    local patch
    # A global request replaces all overrides. Reject concurrent edits rather than losing them.
    patch=$(jq -c --arg node "$node" --arg state "$requested_state" '
        (if $node == "" then {default: $state}
        else {default: "idle"} + .data + {($node): $state}
        end) as $settings |
        [{"op":"test", "path":"/metadata/resourceVersion", "value":.metadata.resourceVersion},
         {"op":"add", "path":"/data", "value":$settings}]
    ' <<< "$config") || return
    run_kubectl patch configmap/aodv2-state --type=json -p "$patch" -o json
}

get_collectors() {
    # A label match alone does not establish ownership of a privileged collector.
    run_kubectl get pods -l app.kubernetes.io/name=aodv2 -o json |
        jq -r --arg owner "$owner" --arg node "$node" --argjson settings "$settings" '
            [.items[] | select(.metadata.deletionTimestamp == null and .spec.nodeName != null)
            | select(any(.metadata.ownerReferences[]?; .controller and .uid == $owner))
            | select($node == "" or .spec.nodeName == $node)]
            | group_by(.spec.nodeName)[]
            | if length > 1 then error("Multiple collectors on " + .[0].spec.nodeName) else .[0] end
            | [.spec.nodeName, .metadata.name, $settings[.spec.nodeName] // $settings.default,
               .status.phase, any(.status.containerStatuses[]?; .name == "collector" and .ready)]
            | @tsv'
}

apply_state() {
    local name=$1 pod=$2
    if run_kubectl exec "$pod" -c collector -- /bin/sh /opt/aodv2/lifecycle/collector_state.sh apply "$requested_state"; then
        echo "$name ($pod): verified AOD service is $requested_state"
    else
        echo "$name ($pod): could not verify $requested_state" >&2
        return 1
    fi
}

daemonset=$(run_kubectl get ds/aodv2 -o json)
owner=$(jq -er '.metadata.uid' <<< "$daemonset")
config=$(run_kubectl get configmap/aodv2-state -o json)
if [[ $action != status ]]; then
    config=$(save_state)
    echo "Saved ${node:-all nodes}: $requested_state"
fi
settings=$(jq -c '{default:"idle"} + .data' <<< "$config")

pods=$(get_collectors)
if [[ -z $pods && -n $node ]]; then
    desired=$(jq -r --arg node "$node" '.[$node] // .default' <<< "$settings")
    if [[ $desired == idle ]]; then desired="idle (AOD stopped)"; fi
    echo "$node: no collector pod. The next collector on this node will be $desired." >&2
    exit 1
elif [[ -z $pods ]]; then
    echo "No collector pods. Saved state for future pods: $settings" >&2
    exit 1
fi

if [[ $action == status ]]; then
    echo "Saved state: $settings"
    node_width=4
    pod_width=3
    while IFS=$'\t' read -r name pod _; do
        (( ${#name} > node_width )) && node_width=${#name}
        (( ${#pod} > pod_width )) && pod_width=${#pod}
    done <<< "$pods"
    row="%-${node_width}s  %-${pod_width}s  %-10s  %-9s  %s\n"
    printf "$row" NODE POD AOD_TARGET POD_PHASE COLLECTOR_READINESS
    while IFS=$'\t' read -r name pod desired phase ready; do
        readiness=NotReady
        [[ $ready == true ]] && readiness=Ready
        printf "$row" "$name" "$pod" "$desired" "$phase" "$readiness"
    done <<< "$pods"
    exit 0
fi

# Apply in parallel so one slow node cannot delay the others.
failed=0
jobs=()
if [[ -z $node ]]; then
    expected=$(jq -er '.status.desiredNumberScheduled' <<< "$daemonset")
    found=$(wc -l <<< "$pods")
    if (( found != expected )); then
        echo "Found $found collector pods for $expected expected nodes" >&2
        failed=1
    fi
fi

while read -r name pod desired phase _; do
    if [[ $phase != Running ]]; then
        echo "$name ($pod): $phase, saved $desired for the next start" >&2
        failed=1
        continue
    fi
    apply_state "$name" "$pod" &
    jobs+=("$!")
done <<< "$pods"

for pid in "${jobs[@]}"; do
    wait "$pid" || failed=1
done

current=$(run_kubectl get configmap/aodv2-state -o json)
if ! jq -e --argjson saved "$settings" --arg node "$node" '
    if $node == "" then .data == $saved else .data[$node] == $saved[$node] end
' <<< "$current" >/dev/null; then
    echo "Saved state changed during the operation; check status" >&2
    exit 1
fi
exit "$failed"
