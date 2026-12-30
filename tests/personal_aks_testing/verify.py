"""Verify exported workload-time bundles without printing mount table contents."""
import argparse
import re
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("node_directory", type=Path)
    parser.add_argument("trigger_log", type=Path)
    parser.add_argument("workload_uid")
    args = parser.parse_args()
    windows = {key: int(value) for key, value in re.findall(
        r"^(WRITE start_ns|WRITE end_ns|LOOKUP start_ns|LOOKUP end_ns) (\d+)$",
        args.trigger_log.read_text(), re.M,
    )}
    for kind, op in (("latency", "WRITE"), ("error", "LOOKUP")):
        start, end = windows[f"{op} start_ns"], windows[f"{op} end_ns"]
        for path in sorted(args.node_directory.glob(f"aod_quick_*_nfs_{kind}.tar.zst")):
            if not start <= int(path.name.split("_")[2]) <= end + 5_000_000_000:
                continue
            member = path.name.removesuffix(".tar.zst") + "/mounts.log"
            rows = subprocess.check_output(["tar", "--zstd", "-xOf", path, member])
            if any(len(r) >= 3 and r[2] == b"nfs4" and args.workload_uid.encode() in r[1].split(b"/")
                   for r in map(bytes.split, rows.splitlines())):
                print(f"{kind}: {path.name} contains the workload's node NFS mount")
                break
        else:
            raise SystemExit(f"FAIL: no {kind} bundle with matching time and workload mount")


if __name__ == "__main__":
    main()
