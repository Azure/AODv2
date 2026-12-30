"""One persistent worker per demo application, streamed through kubectl exec."""

import errno
import json
import os
import tempfile
import time

def expect(error, function, *args):
    try:
        function(*args)
    except OSError as e:
        if e.errno == error:
            return
        raise
    raise RuntimeError(f"Expected {errno.errorcode[error]}")


def prepare(folder):
    """Create everything the operations need, so each one is a single step later."""
    for name in ("rename-me", "remove-me"):
        open(f"{folder}/{name}", "x").close()
    os.mkdir(f"{folder}/list-me")
    os.mkdir(f"{folder}/full")
    open(f"{folder}/full/file", "x").close()
    data = open(f"{folder}/data", "x+b", buffering=0)
    write(data)
    return data


def write(data):
    os.pwrite(data.fileno(), os.urandom(65536), 0)
    os.fsync(data.fileno())


def slow_write(path):
    # 64 write requests at once queue behind each other, so each one really takes longer.
    with open(path, "xb", buffering=0) as file:
        file.write(bytes(64 * 2**20))
        os.fsync(file.fileno())


def read(data):
    # Drop the cached copy, so the read really goes to the NFS server.
    os.posix_fadvise(data.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    if len(os.pread(data.fileno(), 65536, 0)) != 65536:
        raise RuntimeError("Short read from demo file")


def operate(folder, data, target, operation):
    {
        "READ": lambda: read(data),
        "WRITE": lambda: write(data),
        "OPEN": lambda: open(f"{folder}/new-file", "x").close(),
        "MKDIR": lambda: os.mkdir(f"{folder}/new-folder"),
        "READDIR": lambda: os.listdir(f"{folder}/list-me"),
        "CHMOD": lambda: os.chmod(f"{folder}/data", 0o640),
        "RENAME": lambda: os.rename(f"{folder}/rename-me", f"{folder}/renamed"),
        "SYMLINK": lambda: os.symlink("data", f"{folder}/shortcut"),
        "REMOVE": lambda: os.unlink(f"{folder}/remove-me"),
        "LINK": lambda: os.link(f"{folder}/data", f"{folder}/hard-link"),
        "SLOW WRITE": lambda: slow_write(f"{folder}/{target}"),
        "BAD LOOKUP": lambda: expect(errno.ENOENT, os.stat, f"{folder}/{target}"),
        "BAD REMOVE": lambda: expect(errno.ENOTEMPTY, os.rmdir, f"{folder}/full"),
        "BAD OPEN": lambda: expect(errno.ENOENT, os.open, f"{folder}/{target}", os.O_RDONLY),
    }[operation]()


def main():
    directory = "/mnt/nfs"
    with open("/proc/self/mounts") as mounts:
        for row in map(str.split, mounts):
            if row[1:3] == [directory, "nfs4"] and "vers=4.1" in row[3].split(","):
                break
        else:
            raise SystemExit("Expected an NFSv4.1 test share at /mnt/nfs")

    target = json.loads(input())
    with tempfile.TemporaryDirectory(dir=directory, prefix="aod-demo-") as folder:
        with prepare(folder) as data:
            print("READY")
            start, schedule = json.loads(input())
            for second, operation in enumerate(schedule):
                time.sleep(max(0, start + second - time.time()))
                before = time.time_ns()
                # A new name each time, or Linux answers from its cache without asking the server.
                operate(folder, data, f"{target}-{second}", operation)
                print(json.dumps([operation, before, time.time_ns()]))


if __name__ == "__main__":
    main()
