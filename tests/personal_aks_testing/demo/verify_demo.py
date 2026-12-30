"""List each problem in the demo workload and when AOD detected it, using the copied bundles."""

import argparse
import json
import sys
from pathlib import Path

# Demo operation -> AOD anomaly type.
EXPECTED = {"SLOW WRITE": "latency", "BAD LOOKUP": "error", "BAD REMOVE": "error", "BAD OPEN": "error"}
SLACK_NS = 5_000_000_000


def verify(run, bundles):
    apps = json.loads((run / "events.json").read_text())["apps"]
    print(f"{'App':<12}{'Second':<8}{'Operation':<13}Detected after")
    unexpected = set(bundles.glob("*/aod_quick_*_nfs_*.tar.zst"))
    total = found = 0
    for name, app in sorted(apps.items()):
        for second, (operation, start, end) in enumerate(app["events"], 1):
            if operation not in EXPECTED:
                continue
            times = []
            for bundle in (bundles / app["node"]).glob(f"aod_quick_*_nfs_{EXPECTED[operation]}.tar.zst"):
                detected = int(bundle.name.split("_")[2])  # AOD puts the detection time in the name.
                if start <= detected <= end + SLACK_NS:
                    times.append(detected)
                    unexpected.discard(bundle)
            total += 1
            found += bool(times)
            print(f"{name:<12}{second:<8}{operation:<13}"
                  + (f"{(min(times) - start) / 1e6:.0f} ms" if times else "not detected"))
    print(f"\nAOD detected {found} of {total} problems.")
    if unexpected:
        print(f"Bundles that match no problem: {len(unexpected)}")
    if found != total or unexpected:
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--bundles", type=Path, help="override the default RUN/bundles after a retry")
    args = parser.parse_args()
    verify(args.run, args.bundles or args.run / "bundles")
