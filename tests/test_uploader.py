import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml
from azure.core.exceptions import ClientAuthenticationError, ResourceExistsError

from src.ConfigManager import ConfigManager
from src.SpaceWatcher import SpaceWatcher
from src.Uploader import Uploader, uploaded_marker
from src.utils.config_schema import UploadConfig

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "../config/config.yaml")


class FakeContainer:
    def __init__(self, fail_with=None):
        self.blobs = {}
        self.fail_with = fail_with

    def upload_blob(self, name, data, overwrite):
        assert overwrite is False
        if self.fail_with:
            raise self.fail_with
        if name in self.blobs:
            raise ResourceExistsError("BlobAlreadyExists")
        self.blobs[name] = data.read()


def make_controller(output_dir, enabled=True, max_mb=200):
    upload = UploadConfig(enabled=enabled, account_url="https://a.blob.core.windows.net",
                          container="c", prefix="aodv2")
    config = SimpleNamespace(aod_output_dir=output_dir, upload=upload,
                             cleanup={"max_total_log_size_mb": max_mb})
    return SimpleNamespace(config=config, stop_event=threading.Event())


class UploaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.batches = Path(self.tmp) / "batches"
        self.batches.mkdir()
        self.uploader = Uploader(make_controller(self.tmp))
        self.container = FakeContainer()
        self.uploader._container = self.container

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def package(self, name, data=b"x"):
        path = self.batches / name
        path.write_bytes(data)
        return path

    def test_uploads_sealed_packages_once(self):
        first = self.package("aod_quick_1.tar.zst", b"one")
        self.package("aod_quick_2.tar.zst.part")
        (self.batches / "aod_quick_3").mkdir()

        self.assertEqual(self.uploader.upload_pending(), 1)
        self.assertEqual(self.container.blobs,
                         {f"{self.uploader.blob_prefix}/aod_quick_1.tar.zst": b"one"})
        self.assertTrue(uploaded_marker(first).exists())
        self.assertEqual(self.uploader.upload_pending(), 0)

    def test_existing_blob_counts_as_uploaded(self):
        package = self.package("aod_quick_1.tar.zst")
        self.container.blobs[f"{self.uploader.blob_prefix}/{package.name}"] = b"x"

        self.uploader.upload_pending()
        self.assertTrue(uploaded_marker(package).exists())

    def test_failure_leaves_packages_for_next_pass(self):
        package = self.package("aod_quick_1.tar.zst")
        self.container.fail_with = ClientAuthenticationError("no identity")

        with self.assertRaises(ClientAuthenticationError):
            self.uploader.upload_pending()
        self.assertFalse(uploaded_marker(package).exists())

        self.container.fail_with = None
        self.assertEqual(self.uploader.upload_pending(), 1)
        self.assertTrue(uploaded_marker(package).exists())


class SpaceWatcherUploadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.batches = Path(self.tmp) / "batches"
        self.batches.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_uses_top_level_output_dir(self):
        watcher = SpaceWatcher(make_controller(self.tmp))
        self.assertEqual(watcher.batches_dir, self.batches)

    def test_size_cleanup_evicts_uploaded_first_and_skips_unsealed(self):
        mb = b"x" * 1024 * 1024
        old_pending = self.batches / "aod_quick_1.tar.zst"
        new_uploaded = self.batches / "aod_quick_2.tar.zst"
        old_pending.write_bytes(mb)
        new_uploaded.write_bytes(mb)
        os.utime(old_pending, (1, 1))
        uploaded_marker(new_uploaded).touch()
        staging = self.batches / "aod_quick_3"
        staging.mkdir()
        part = self.batches / "aod_quick_4.tar.zst.part"
        part.write_bytes(mb)

        # Cleanup drains to half the cap (1.25 MB), so exactly one package goes.
        SpaceWatcher(make_controller(self.tmp, max_mb=2.5)).cleanup_by_size()

        self.assertFalse(new_uploaded.exists())
        self.assertFalse(uploaded_marker(new_uploaded).exists())
        self.assertTrue(old_pending.exists())
        self.assertTrue(staging.exists())
        self.assertTrue(part.exists())

    def test_age_cleanup_removes_marker_with_package(self):
        package = self.batches / "aod_quick_1.tar.zst"
        package.write_bytes(b"x")
        os.utime(package, (1, 1))
        uploaded_marker(package).touch()

        with self.assertNoLogs("src.SpaceWatcher", level="WARNING"):
            SpaceWatcher(make_controller(self.tmp)).cleanup_by_age()

        self.assertFalse(package.exists())
        self.assertFalse(uploaded_marker(package).exists())


class UploadConfigTest(unittest.TestCase):
    def load(self, upload):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        data["upload"] = upload
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(data, f)
        try:
            return ConfigManager(f.name).data.upload
        finally:
            os.unlink(f.name)

    def test_absent_section_means_disabled(self):
        self.assertFalse(self.load(None).enabled)

    def test_enabled_requires_destination(self):
        with self.assertRaises(ValueError):
            self.load({"enabled": True, "container": "c"})

    def test_rejects_unknown_keys(self):
        with self.assertRaises(ValueError):
            self.load({"enabled": False, "acount_url": "typo"})


if __name__ == "__main__":
    unittest.main()
