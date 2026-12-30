"""Run via stdin in one collector; only the private test directory is pruned."""

import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from SpaceWatcher import SpaceWatcher


def wait_for_removal(path: Path) -> None:
    deadline = time.monotonic() + 10
    while path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError(f"SpaceWatcher did not remove {path.name}")
        time.sleep(0.1)


def check_files(directory: Path, expected: set[Path]) -> None:
    actual = set(directory.iterdir())
    if actual != expected:
        raise RuntimeError(f"Expected {sorted(expected)}, found {sorted(actual)}")


def run(volume: Path) -> None:
    with tempfile.TemporaryDirectory(dir=volume, prefix="spacewatcher-test-") as root:
        cleanup = {
            "aod_output_dir": root,
            "cleanup_interval_sec": 1,
            "max_log_age_days": 1,
            "max_total_log_size_mb": 1,
        }
        stop = threading.Event()
        controller = SimpleNamespace(config=SimpleNamespace(cleanup=cleanup), stop_event=stop)
        watcher = SpaceWatcher(controller)
        batches = Path(root) / "batches"
        if watcher.batches_dir != batches:
            raise RuntimeError("Refusing to run outside the private test directory")
        batches.mkdir()
        old = batches / "aod_expired.tar.zst"
        partial = batches / "aod_partial.tar.zst.tmp"
        now = time.time()
        for path in (old, partial):
            path.touch()
            os.utime(path, (now - 2 * 86400,) * 2)

        def bundle(name: str, age_sec: int) -> Path:
            path = batches / f"aod_{name}.tar.zst"
            with path.open("xb") as file:
                file.truncate(350 * 1024)
            os.utime(path, (now - age_sec,) * 2)
            return path

        first = bundle("first", 60)
        worker = threading.Thread(target=watcher.run)
        worker.start()
        try:
            wait_for_removal(old)
            check_files(batches, {partial, first})
            print("PASS age: expired removed; fresh and partial retained", flush=True)
            second = bundle("second", 30)
            third = bundle("third", 0)
            wait_for_removal(first)
        finally:
            stop.set()
            worker.join()
        check_files(batches, {partial, second, third})
        if second.stat().st_size + third.stat().st_size != 700 * 1024:
            raise RuntimeError("Expected 700 KiB of retained bundles")
        print("PASS size: oldest of three removed; 700 KiB and partial file retained")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run(Path("/var/lib/aod"))
