"""Export completed AOD archives from an AKS cluster using kubectl."""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


REMOTE_BUNDLE_DIR = "/var/lib/aod/batches"
LIST_BUNDLES_SCRIPT = Path(__file__).with_name("list_bundles.py")


def parse_utc_ns(value):
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected UTC YYYY-MM-DDTHH:MM:SSZ") from exc
    seconds = (dt - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(seconds=1)
    return seconds * 1_000_000_000


def parse_bundle_detection_time_ns(filename):
    """Return the detection time in a bundle filename, or None if the name doesn't match."""
    # aod_quick_1775037900123456789_nfs_error.tar.zst: a quick bundle for an NFS
    # error; the number is when AOD detected it, in nanoseconds since the Unix epoch.
    match = re.fullmatch(
        r"aod_(?:quick|capture)_(?P<detection_time_ns>[0-9]+)_[a-z]+(?:_[a-z]+)+\.tar\.zst",
        filename,
    )
    return int(match["detection_time_ns"]) if match else None


def select_bundles_in_window(bundle_entries, start_ns, end_ns):
    """Return the listed (name, size) bundles detected in [start_ns, end_ns), by name."""
    selected = []
    for filename, size_bytes in sorted(bundle_entries):
        detection_time_ns = parse_bundle_detection_time_ns(filename)
        if detection_time_ns is not None and start_ns <= detection_time_ns < end_ns:
            selected.append((filename, size_bytes))
    return selected


def run_kubectl_json(command):
    output = subprocess.check_output(command + ["-o", "json"])
    return json.loads(output)


def find_collector_pods_by_node(kubectl, requested_nodes):
    """Return each discovered node's (pod name, error) pair.

    Only one of pod name and error is set. With no requested nodes, use the DaemonSet's scope.
    """
    daemonset = run_kubectl_json(kubectl + ["get", "ds", "aodv2"])
    pods = run_kubectl_json(kubectl + ["get", "pods", "-l", "app.kubernetes.io/name=aodv2"])["items"]
    daemonset_uid = daemonset["metadata"]["uid"]
    collector_pods_by_node = {}
    terminating_pods_by_node = {}
    for pod in pods:
        metadata = pod["metadata"]
        owners = metadata.get("ownerReferences", [])
        # Other pods can have the same label; only use collectors controlled by this DaemonSet.
        controlled_by_daemonset = False
        for owner in owners:
            if not owner.get("controller"):
                continue
            if owner["uid"] == daemonset_uid:
                controlled_by_daemonset = True
                break
        if not controlled_by_daemonset:
            continue

        pod_node = pod["spec"].get("nodeName")
        if not pod_node:
            continue

        # Without --nodes or --node, requested_nodes is empty, so all collector nodes are in scope.
        if requested_nodes and pod_node not in requested_nodes:
            continue

        pod_name = metadata["name"]
        # A terminating pod is never used for export, but its name can explain a missing replacement.
        if metadata.get("deletionTimestamp"):
            terminating_pods_by_node[pod_node] = pod_name
        elif pod_node in collector_pods_by_node:
            collector_pods_by_node[pod_node] = (None, "multiple AODv2 collector pods match this node")
        elif pod["status"]["phase"] == "Running":
            collector_pods_by_node[pod_node] = (pod_name, None)
        else:
            phase = pod["status"]["phase"]
            collector_pods_by_node[pod_node] = (None, f"AODv2 pod {pod_name} is not running (phase: {phase})")

    for node, pod_name in terminating_pods_by_node.items():
        if node not in collector_pods_by_node:
            collector_pods_by_node[node] = (None, f"AODv2 pod {pod_name} is marked for deletion; no replacement found")

    return collector_pods_by_node


def list_bundles_in_pod(collector_exec):
    """Return [name, size] for each candidate archive, or None if the bundle directory is absent.

    The helper runs from stdin, so nothing is installed or created in the pod.
    An unavailable pod or an invalid bundle path raises CalledProcessError.
    """
    script = LIST_BUNDLES_SCRIPT.read_bytes()

    command = [*collector_exec, "-i", "--", "python3", "-", REMOTE_BUNDLE_DIR]

    output = subprocess.check_output(command, input=script)

    return json.loads(output)


def copy_verified_bundle(collector_exec, name, expected_size, destination):
    """Copy a remote bundle to the new file `destination` only if it is complete."""
    partial = destination.with_name(destination.name + ".partial")
    try:
        with partial.open("xb") as output:
            subprocess.run([*collector_exec, "--", "cat", f"{REMOTE_BUNDLE_DIR}/{name}"], stdout=output, check=True)
        if expected_size <= 0 or partial.stat().st_size != expected_size:
            raise OSError(f"{name}: transfer size does not match the listed archive")
        # AOD can still be writing a listed archive, even if the size matches.
        subprocess.run(["zstd", "-qt", "--", partial], check=True)
        subprocess.run(["tar", "--zstd", "-tf", partial], stdout=subprocess.DEVNULL, check=True)
        partial.rename(destination)
    finally:
        partial.unlink(missing_ok=True)


def export_node_bundles(kubectl, pod, node_dir, start_ns, end_ns):
    """Copy one collector's bundles detected in the window into a new node_dir.

    Return the number copied, or None if the remote bundle directory is absent. If a copy fails,
    the error propagates and earlier verified copies are kept.
    """
    collector_exec = [*kubectl, "exec", pod, "-c", "collector"]
    bundle_entries = list_bundles_in_pod(collector_exec)
    if bundle_entries is None:
        return None
    node_dir.mkdir(mode=0o700)
    selected_bundles = select_bundles_in_window(bundle_entries, start_ns, end_ns)
    for filename, size_bytes in selected_bundles:
        copy_verified_bundle(collector_exec, filename, size_bytes, node_dir / filename)
    return len(selected_bundles)


def export(args):
    kubectl = ["kubectl", "-n", args.namespace]
    if args.context is not None:
        kubectl.extend(["--context", args.context])
    # Omitting --nodes and --node leaves args.nodes as None. An empty set means no node filter.
    requested_nodes = set(args.nodes or [])
    collector_pods_by_node = find_collector_pods_by_node(kubectl, requested_nodes)
    for node in sorted(requested_nodes.difference(collector_pods_by_node)):
        print(f"{node}: skipping: no AODv2 collector pod found", file=sys.stderr)

    available_pods = {}
    for node in sorted(collector_pods_by_node):
        pod, error = collector_pods_by_node[node]
        if error:
            print(f"{node}: skipping: {error}", file=sys.stderr)
        else:
            available_pods[node] = pod
    if not available_pods:
        raise ValueError("no usable AODv2 collector pods in the requested scope")

    args.output.mkdir(mode=0o700)  # Require a fresh directory; never merge incidents.
    failed = False
    for node, pod in available_pods.items():
        try:
            count = export_node_bundles(kubectl, pod, args.output / node, args.start, args.end)
            if count is None:
                print(f"{node}: no logs available ({REMOTE_BUNDLE_DIR} does not exist)")
            else:
                print(f"{node}: {count} completed archives in window")
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"{node}: export incomplete: {exc}", file=sys.stderr)
            failed = True
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", help="kubeconfig context (default: kubectl's current context)")
    parser.add_argument("--namespace", default="aod-system")
    parser.add_argument("--start", default=0, type=parse_utc_ns, help="inclusive UTC time (default: Unix epoch)")
    parser.add_argument("--end", default=float("inf"), type=parse_utc_ns, help="exclusive UTC time (default: no upper bound)")
    parser.add_argument("--nodes", "--node", metavar="NODE", nargs="+", action="extend",
                        help="limit export to the named Kubernetes nodes (default: all)")
    parser.add_argument("--output", required=True, type=Path, help="new local directory")
    args = parser.parse_args()
    if args.context == "":
        parser.error("--context must not be empty")
    if args.end <= args.start:
        parser.error("--end must be later than --start")
    os.umask(0o077)
    try:
        return export(args)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Export failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
