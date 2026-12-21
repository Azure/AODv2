"""List candidate AOD archives inside a collector pod."""

import json
import os
import sys


def list_bundles(directory):
    """Return filename/size pairs, or None if the bundle directory is absent."""
    root, name = os.path.split(directory)
    if name not in os.listdir(root):
        return None

    with os.scandir(directory) as entries:
        bundles = []
        for entry in entries:
            if entry.name.endswith(".tar.zst") and entry.is_file(follow_symlinks=False):
                size = entry.stat(follow_symlinks=False).st_size
                bundles.append((entry.name, size))
        return bundles


if __name__ == "__main__":
    print(json.dumps(list_bundles(sys.argv[1])))
