"""Run via stdin in the separate test workload, never in the collector."""
import os
import tempfile
import time
import uuid

with open("/proc/self/mounts") as mounts:
    if not any(row[1:3] == ["/mnt/nfs", "nfs4"] and "vers=4.1" in row[3].split(",")
               for row in map(str.split, mounts)):
        raise SystemExit("Expected a writable, dedicated NFSv4.1 test mount at /mnt/nfs")

with tempfile.NamedTemporaryFile(dir="/mnt/nfs", prefix="aod-test-") as file:
    time.sleep(2)  # Separate creation from the measured write and lookup.
    print("WRITE start_ns", time.time_ns(), flush=True)
    file.write(b"x" * 65536)
    file.flush()
    os.fsync(file.fileno())
    print("WRITE end_ns", time.time_ns(), flush=True)
    time.sleep(2)
    print("LOOKUP start_ns", time.time_ns(), flush=True)
    try:
        os.stat("/mnt/nfs/aod-missing-" + uuid.uuid4().hex)
    except FileNotFoundError:
        print("LOOKUP end_ns", time.time_ns(), flush=True)
    else:
        raise RuntimeError("Expected a missing-name lookup")
