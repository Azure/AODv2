import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from SpaceWatcher import SpaceWatcher
from src.ConfigManager import ConfigManager


class TestConfigManager(unittest.TestCase):
    def test_load_config(self):
        config_path = os.path.join(
            os.path.dirname(__file__), "../config/config.yaml"
        )
        cm = ConfigManager(config_path)
        self.assertIsNotNone(cm.data)

    def test_invalid_mounts_path(self):
        for value in (None, 42, "   "):
            with self.subTest(value=value):
                settings = {
                    "watch_interval_sec": 1,
                    "aod_output_dir": "/tmp",
                    "anomalies": {},
                    "cleanup": {},
                    "mounts_path": value,
                }
                with patch.object(ConfigManager, "_load_yaml", return_value=settings):
                    with self.assertRaisesRegex(ValueError, "mounts_path"):
                        ConfigManager("config.yaml")

    def test_cleanup_directory_inherits_output_dir_unless_overridden(self):
        output = "/custom/aod"
        for cleanup, expected in [
            ({}, output),
            ({"aod_output_dir": "/other/aod"}, "/other/aod"),
        ]:
            with self.subTest(cleanup=cleanup):
                settings = {
                    "watch_interval_sec": 1,
                    "aod_output_dir": output,
                    "anomalies": {},
                    "cleanup": cleanup,
                }
                with patch.object(ConfigManager, "_load_yaml", return_value=settings):
                    config = ConfigManager("config.yaml").data
                watcher = SpaceWatcher(SimpleNamespace(config=config))
                self.assertEqual(watcher.batches_dir, Path(expected) / "batches")


if __name__ == "__main__":
    unittest.main()
