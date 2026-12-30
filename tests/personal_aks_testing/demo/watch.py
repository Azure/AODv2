"""Live demo screens for all three nodes: AOD logs, AOD CPU and memory, or NFS operations."""

import argparse
import json
import re
import subprocess
import sys
import threading
import time

# Each remote loop prints one JSON line a second and exits when kubectl disconnects.
LOOP = """
import json, os, select, sys, time
def text(path):
    with open(path) as f: return f.read()
while True:
    try: print(json.dumps(sample()), flush=True)
    except FileNotFoundError: print("null", flush=True)
    if select.select([sys.stdin], [], [], 1)[0]: break
"""
USAGE = """
# CPU of the AOD service; memory of the whole container, which is what its limit counts.
POD = "/sys/fs/cgroup"
GROUP = POD + "/system.slice/aodv2.service"
def sample():
    cpu = int(text(GROUP + "/cpu.stat").split()[1])
    cache = next(int(r.split()[1]) for r in text(POD + "/memory.stat").splitlines() if r.startswith("inactive_file "))
    ticks = {}
    for pid in text(GROUP + "/cgroup.procs").split():
        try: name, rest = text(f"/proc/{pid}/stat").split("(", 1)[1].rsplit(")", 1)
        except FileNotFoundError: continue
        ticks[name] = ticks.get(name, 0) + sum(map(int, rest.split()[11:13])) * 10000
    return [time.monotonic(), cpu, int(text(POD + "/memory.current")) - cache, ticks]
"""
OPS = """
def sample():
    mount = next(m for m in text("/proc/self/mountstats").split("device ") if " mounted on /mnt/nfs " in m)
    rows = [r.split() for r in mount.split("per-op statistics")[1].splitlines() if r.strip()]
    return {r[0].rstrip(":"): [int(r[1]), int(r[9]), int(r[8])] for r in rows}
"""
PROCESSES = {"Controller": "AOD", "nfsslower": "nfsslower", "nfsiosnoop": "nfsiosnoop", "tcpdump": "tcpdump"}
SHOWN = ["READ", "WRITE", "OPEN", "CREATE", "READDIR", "SETATTR", "RENAME", "SYMLINK", "REMOVE", "LOOKUP", "LINK"]
NOTES = {"CREATE": "make folder", "READDIR": "list folder", "SETATTR": "chmod", "LINK": "hard link"}
LOG_LINES = re.compile(r"started successfully|detected anomaly|Completed log|snapshot bundled| WARNING: | ERROR: ")


def paint(color, value):
    return f"\033[{color}m{value}\033[0m"


def shorten(line):
    """Keep AOD's own words, without the Python names and the long paths."""
    line = re.sub(r"AnomalyKey\(protocol=<\S+ '(\w+)'>, anomaly_type=<\S+ '(\w+)'>\)", r"\1 \2", line)
    line = re.sub(r"for anomaly event \{.*\}, quick=", "", line)
    line = re.sub(r" \(coalesced .*|, at UTC time .*|/var/lib/aod/batches/| \[\w+\] [\w.]+(?= \w+:)", "", line)
    return line.rstrip()


def pod_on(kubectl, node):
    pods = json.loads(subprocess.check_output(
        [*kubectl, "get", "pods", "-l", "app.kubernetes.io/name=aodv2", "-o", "json"]))["items"]
    for pod in pods:
        if (pod["spec"].get("nodeName") == node and pod["status"].get("phase") == "Running"
                and "deletionTimestamp" not in pod["metadata"]):
            return pod["metadata"]["name"]


def follow(find_pod, command, handle):
    """Run a command in a pod and reconnect whenever that pod is replaced."""
    while True:
        try:
            pod = find_pod()
            if pod:
                with subprocess.Popen(command(pod), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, text=True) as process:
                    for line in process.stdout:
                        handle(line)
        except subprocess.CalledProcessError:
            pass
        handle(None)
        time.sleep(1)


def show_usage(nodes, samples, peaks, seen):
    print(paint(1, "AOD on each node: CPU (1000m = 1 core) and memory") + "\n")
    print(f"{'':<16}" + "".join(f"{f'Node {i}':>16}" for i in nodes))
    columns = {}
    for i in nodes:
        old, new = samples[i][0], samples[i][1]
        if old and new and new[1] >= old[1]:
            scale = 1000 * (new[0] - old[0])
            each = {n: max(0, new[3].get(k, 0) - old[3].get(k, 0)) / scale if k in new[3] else None
                    for k, n in PROCESSES.items()}
            cpu = (new[1] - old[1]) / scale
            peaks[i] = max(peaks.get(i, 0), cpu)
            columns[i] = each | {"cpu": cpu, "peak": peaks[i], "mem": new[2] / 2**20}
    def row(name, cell):
        off = {i: "AOD is off" if i in seen else "waiting" for i in nodes}
        print(f"{name:<16}" + "".join(f"{cell(columns[i]) if i in columns else off[i]:>16}" for i in nodes))
    for name in PROCESSES.values():
        if any(c[name] is not None for c in columns.values()):
            row(name, lambda c: "-" if c[name] is None else f"{c[name]:.0f}m")
    print()
    row("Total CPU", lambda c: f"{c['cpu']:.0f}m / 250m")
    row("Highest so far", lambda c: f"{c['peak']:.0f}m / 250m")
    row("Memory", lambda c: f"{c['mem']:.0f} / 512 MB")
    print("\nTotal also counts short jobs, such as compressing a bundle.")


def show_ops(nodes, samples, first, slowest):
    print(paint(1, "NFS operations on each node, counted by the Linux kernel, not by AOD") + "\n")
    print(f"{'':<22}" + "".join(f"{f'Node {i}':>20}" for i in nodes))
    print(f"{'App pods':<22}" + "".join(f"{f'nfs-app-{i}a, {i}b':>20}" for i in nodes) + "\n")
    for op in SHOWN:
        line = f"{op:<9}{NOTES.get(op, ''):<13}"
        for i in nodes:
            new = samples[i][1]
            if not new:
                line += f"{'-':>20}"
                continue
            count, errors, _ = (a - b for a, b in zip(new[op], first[i][op]))
            done, _, spent = (a - b for a, b in zip(new[op], (samples[i][0] or new)[op]))
            slowest[i, op] = max(slowest.get((i, op), 0), spent / done if done else 0)
            slow = slowest[i, op] >= 50
            cell = f"{count}" + (f"  {errors} ERROR" if errors else f"  {slowest[i, op]:.0f} ms" if slow else "")
            line += paint("1;31" if errors else "1;33" if slow else 0, f"{cell:>20}")
        print(line)
    print("\nCounts start when this screen starts. Yellow: averaged over 50 ms in one second. Red: failed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("screen", choices=["logs", "usage", "ops"])
    parser.add_argument("--context", default="sreyas-aks-aod-lab")
    parser.add_argument("--namespace", default="aod-lab")
    args = parser.parse_args()
    kubectl = ["kubectl", "--context", args.context, "-n", args.namespace]
    nodes = {i: subprocess.check_output(
        [*kubectl, "get", "pod", f"nfs-app-{i}a", "-o", "jsonpath={.spec.nodeName}"], text=True) for i in (1, 2, 3)}
    samples = {i: [None, None] for i in nodes}
    first, peaks, slowest, seen = {}, {}, {}, set()

    def watch(i, node):
        def keep(line):
            if line:
                seen.add(i)
            new = json.loads(line) if line else None
            samples[i] = [samples[i][1], new]
            if new:
                first.setdefault(i, new)

        def log(line):
            if line and LOG_LINES.search(line):
                color = 0 if "detected" not in line else "1;33" if "latency" in line else "1;31"
                print(paint(1, f"Node {i} | ") + paint(color, shorten(line)), flush=True)

        def execute(code):
            return lambda pod: [*kubectl, "exec", "-i", pod, "--", "python3", "-u", "-c", code + LOOP]

        if args.screen == "ops":
            follow(lambda: f"nfs-app-{i}a", execute(OPS), keep)
        elif args.screen == "usage":
            follow(lambda: pod_on(kubectl, node), execute(USAGE), keep)
        else:
            follow(lambda: pod_on(kubectl, node),
                   lambda pod: [*kubectl, "logs", "-f", "--tail=5", pod], log)

    for item in nodes.items():
        threading.Thread(target=watch, args=item, daemon=True).start()
    while True:
        time.sleep(1)
        if args.screen != "logs":
            sys.stdout.write("\033[H\033[2J")
            show_ops(nodes, samples, first, slowest) if args.screen == "ops" else show_usage(nodes, samples, peaks, seen)
            sys.stdout.flush()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
