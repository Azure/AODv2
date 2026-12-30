#!/usr/bin/env bash
# Create demo pods only; never modify the PVC or an existing pod.
set -euo pipefail
if [[ $# != 6 ]]; then
  echo "Usage: bash setup.sh CONTEXT NAMESPACE TEST_PVC NODE1 NODE2 NODE3" >&2
  exit 2
fi
k() { kubectl --context "$CTX" -n "$NS" "$@"; }
CTX=${1:?}
NS=${2:?}
PVC=${3:?}
shift 3
if [[ ! $PVC =~ ^[a-z0-9][a-z0-9.-]*$ || $(k get pvc "$PVC" -o jsonpath='{.status.phase}') != Bound ]]; then
  echo "Expected a bound, dedicated test PVC" >&2
  exit 1
fi
if [[ $1 == "$2" || $1 == "$3" || $2 == "$3" ]]; then
  echo "Choose three distinct nodes" >&2
  exit 1
fi
template=$(dirname "$0")/../workload.yaml
index=0
for node in "$@"; do
  host=$(k get node "$node" -o jsonpath='{.metadata.labels.kubernetes\.io/hostname}')
  index=$((index + 1))
  for app in a b; do
    sed -e "s/aod-test-writer-a/nfs-app-$index$app/" \
        -e "s/replace-with-test-hostname/${host:?}/" \
        -e "s/replace-with-dedicated-test-claim/$PVC/" "$template" | k create -f -
  done
done
k wait --for=condition=Ready --timeout=3m pod/nfs-app-{1,2,3}{a,b}
