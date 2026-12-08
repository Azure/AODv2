"""Export completed AOD archives using the operator's current kubectl context."""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


BATCHES = "/var/lib/aod/batches"
BUNDLE = re.compile(r"aod_(?:quick|capture)_([0-9]+)_(?:nfs|aod)_[a-z_]+\.tar\.zst")
LIST_BUNDLES = """
import json, os, sys
with os.scandir(sys.argv[1]) as entries:
    print(json.dumps([(e.name, e.stat(follow_symlinks=False).st_size) for e in entries
                      if e.name.endswith('.tar.zst') and e.is_file(follow_symlinks=False)]))
"""


def timestamp(value):
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected UTC YYYY-MM-DDTHH:MM:SSZ") from exc
    seconds = (dt - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(seconds=1)
    return seconds * 1_000_000_000


def export_node(kubectl, pod, node_dir, start, end):
    remote = [*kubectl, "exec", pod, "-c", "collector", "--"]
    entries = json.loads(subprocess.check_output([*remote, "python3", "-c", LIST_BUNDLES, BATCHES]))
    count = 0
    node_dir.mkdir(mode=0o700)
    for name, size in sorted(entries):
        match = BUNDLE.fullmatch(name)
        if not match or not start <= int(match[1]) < end:
            continue
        partial = node_dir / (name + ".partial")
        try:
            with partial.open("xb") as file:
                subprocess.run([*remote, "cat", f"{BATCHES}/{name}"], stdout=file, check=True)
            if size <= 0 or partial.stat().st_size != size:
                raise OSError(f"{name}: transfer size does not match the listed archive")
            # AOD opens the final filename before writing. A matching size alone
            # does not prove that the compressed frame and tar are readable.
            subprocess.run(["zstd", "-qt", "--", partial], check=True)
            subprocess.run(["tar", "--zstd", "-tf", partial], stdout=subprocess.DEVNULL, check=True)
            partial.rename(node_dir / name)
        finally:
            partial.unlink(missing_ok=True)
        count += 1
    return count


def export(args):
    kubectl = ["kubectl", "-n", args.namespace]
    ds = json.loads(subprocess.check_output([*kubectl, "get", "ds", "aodv2", "-o", "json"]))
    pods = json.loads(subprocess.check_output([
        *kubectl, "get", "pods", "-l", "app.kubernetes.io/name=aodv2", "-o", "json",
    ]))["items"]
    by_node = {}
    for pod in pods:
        meta = pod["metadata"]
        if meta.get("deletionTimestamp") or not any(
            ref["uid"] == ds["metadata"]["uid"] and ref.get("controller")
            for ref in meta.get("ownerReferences", [])
        ):
            continue
        node = pod["spec"].get("nodeName")
        if node and (args.node is None or args.node == node):
            by_node.setdefault(node, []).append(pod)

    desired = ds["status"].get("desiredNumberScheduled", 0) if not args.node else 1
    if not by_node:
        raise ValueError("no scheduled collector for the requested scope")
    failed = len(by_node) != desired
    if failed:
        print(f"Incomplete coverage: {len(by_node)} nodes with pods; expected {desired}.", file=sys.stderr)
    args.output.mkdir(mode=0o700)  # Require a fresh directory; never merge incidents.
    for node, collectors in sorted(by_node.items()):
        if len(collectors) != 1 or collectors[0]["status"]["phase"] != "Running":
            print(f"{node}: expected one running collector", file=sys.stderr)
            failed = True
            continue
        try:
            count = export_node(kubectl, collectors[0]["metadata"]["name"], args.output / node,
                                args.start, args.end)
            print(f"{node}: {count} completed archives in window")
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"{node}: export incomplete: {exc}", file=sys.stderr)
            failed = True
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default="aod-system")
    parser.add_argument("--start", required=True, type=timestamp, help="inclusive UTC time")
    parser.add_argument("--end", required=True, type=timestamp, help="exclusive UTC time")
    parser.add_argument("--node", help="limit export to one Kubernetes node name")
    parser.add_argument("--output", required=True, type=Path, help="new local directory")
    args = parser.parse_args()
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
