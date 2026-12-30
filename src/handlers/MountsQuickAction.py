from base.QuickAction import QuickAction


class MountsQuickAction(QuickAction):
    def __init__(self, batches_root: str, mounts_path: str = "/proc/mounts"):
        """Args:
        batches_root (str): Root directory for log batches.
        mounts_path (str): Path to the mount table.
        """
        super().__init__(batches_root, "mounts.log")
        self.mounts_path = mounts_path

    def get_command(self) -> tuple[list[str], str]:
        return ["cat", self.mounts_path], "cat"
