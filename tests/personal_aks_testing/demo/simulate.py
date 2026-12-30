"""Run six simultaneous ten-second workloads and save their actual operation times."""

import argparse
import json
import random
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

NORMAL = ["READ", "WRITE", "OPEN", "MKDIR", "READDIR", "CHMOD", "RENAME", "SYMLINK", "REMOVE", "LINK"]
SLOW = "SLOW WRITE"
ERRORS = ["BAD LOOKUP", "BAD REMOVE", "BAD OPEN"]  # One kind per node.
CHANCE = 0.1


def schedules(rng):
    # Every operation has a 10% chance of going wrong: slow in app a, an error in app b.
    plans = {}
    for node, error in enumerate(ERRORS, 1):
        for app, anomaly in (("a", SLOW), ("b", error)):
            plans[f"nfs-app-{node}{app}"] = [
                anomaly if rng.random() < CHANCE else normal for normal in rng.sample(NORMAL, 10)]
    return plans


def utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(kubectl, directory, seed):
    directory.mkdir(mode=0o700)
    plans = schedules(random.Random(seed))
    pods = json.loads(subprocess.check_output([*kubectl, "get", "pods", *plans, "-o", "json"]))["items"]
    apps = {}
    for pod in pods:
        name = pod["metadata"]["name"]
        apps[name] = {"node": pod["spec"]["nodeName"], "uid": pod["metadata"]["uid"], "events": []}
    nodes = []
    for index in range(1, 4):
        node = apps[f"nfs-app-{index}a"]["node"]
        if node in nodes or apps[f"nfs-app-{index}b"]["node"] != node:
            raise RuntimeError("Expected one application pair on each of three distinct nodes")
        nodes.append(node)

    worker = Path(__file__).with_name("workload.py").read_text()
    workers = {}
    print("Preparing test files...", flush=True)
    preparation_ns = time.time_ns()
    with ExitStack() as stack:
        for name in plans:
            process = subprocess.Popen(
                [*kubectl, "exec", "-i", name, "-c", "workload", "--", "python3", "-u", "-c", worker],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            workers[name] = stack.enter_context(process)
            # A unique file name, to find this exact operation in AOD's trace later.
            apps[name]["target"] = f"{name}-{seed:x}-{preparation_ns // 10**9:x}"
            process.stdin.write(json.dumps(apps[name]["target"]) + "\n")
            process.stdin.flush()
        for name, process in workers.items():
            if process.stdout.readline().strip() != "READY":
                raise RuntimeError(f"{name}: failed to prepare NFS worker")
        start = int(time.time()) + 7
        for name, process in workers.items():
            process.stdin.write(json.dumps([start, plans[name]]) + "\n")
            process.stdin.close()
        print("       |         Node 1          |         Node 2          |         Node 3", flush=True)
        print("Second |    App 1A      App 1B   |    App 2A      App 2B   |    App 3A      App 3B", flush=True)
        totals = Counter()
        for second in range(10):
            row = []
            for name, process in workers.items():
                line = process.stdout.readline()
                if not line:
                    raise RuntimeError(f"{name}: worker stopped at second {second + 1}")
                op, before, after = json.loads(line)
                if op != plans[name][second] or not start + second <= before / 1e9 < start + second + 1:
                    raise RuntimeError(f"{name}: missed schedule at second {second + 1}")
                apps[name]["events"].append([op, before, after])
                totals[op] += 1
                cell = f"{op:^11}"
                if sys.stdout.isatty():
                    color = "1;33" if op == SLOW else "1;31" if op in ERRORS else "32"
                    cell = f"\033[{color}m{cell}\033[0m"
                row.append(cell)
            print(f"{second + 1:>5}  | " + " | ".join(" ".join(row[i:i+2]) for i in (0, 2, 4)), flush=True)
        for name, process in workers.items():
            if process.wait(timeout=20):
                raise RuntimeError(f"{name}: worker failed")
    anomalies = totals[SLOW] + sum(totals[op] for op in ERRORS)
    print(f"Completed: {sum(totals.values())} operations, {anomalies} went wrong. Waiting for AOD...", flush=True)
    time.sleep(7)
    evidence = {"seed": seed, "preparation_ns": preparation_ns, "apps": apps}
    (directory / "events.json").write_text(json.dumps(evidence, indent=2))
    (directory / "start").write_text(utc(start) + "\n")
    (directory / "end").write_text(utc(int(time.time()) + 1) + "\n")
    print(f"Workload evidence: {directory}  (seed {seed})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--run", type=Path, required=True, help="new results directory")
    parser.add_argument("--seed", type=int, default=random.randrange(2**32))
    args = parser.parse_args()
    run(["kubectl", "--context", args.context, "-n", args.namespace], args.run, args.seed)
