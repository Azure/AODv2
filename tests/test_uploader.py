import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from src.ConfigManager import ConfigManager
from src.SpaceWatcher import SpaceWatcher
from src.Uploader import Uploader, uploaded_marker
from src.utils.config_schema import UploadConfig
from utils.azure_blob import AzureError

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "../config/config.yaml")


class FakeAzure(ThreadingHTTPServer):
    """Local stand-in for the managed identity endpoint and Blob Storage."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeAzureHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.blobs = {}
        self.requests = []
        self.fail = None  # (status, x-ms-error-code) returned for every upload
        self.stall_token = False  # send token headers, then stall the body
        self.arc_key = None  # when set, token requests must send "Basic <arc_key>"
        self.arc_key_file = None
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()


class FakeAzureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.requests.append(("GET", self.path, self.headers))
        if server.stall_token:
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.flush()
            time.sleep(1)
            return
        if server.arc_key and self.headers.get("Authorization") != f"Basic {server.arc_key}":
            self._reply(401, headers={"WWW-Authenticate": f"Basic realm={server.arc_key_file}"})
            return
        token = {"access_token": "tok", "expires_on": str(int(time.time()) + 3600)}
        self._reply(200, json.dumps(token).encode())

    def do_PUT(self):
        server = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        name = urllib.parse.unquote(self.path.split("/", 2)[2])  # /<container>/<blob>
        server.requests.append(("PUT", name, self.headers))
        if server.fail:
            self._reply(server.fail[0], headers={"x-ms-error-code": server.fail[1]})
        elif name in server.blobs and self.headers.get("If-None-Match") == "*":
            self._reply(409, headers={"x-ms-error-code": "BlobAlreadyExists"})
        else:
            server.blobs[name] = body
            self._reply(201)

    def _reply(self, status, body=b"", headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_controller(output_dir, max_mb=200, **upload):
    upload = UploadConfig(**{"enabled": True, "account_url": "https://a.blob.core.windows.net",
                             "container": "c", "prefix": "aodv2", **upload})
    config = SimpleNamespace(aod_output_dir=output_dir, upload=upload,
                             cleanup={"max_total_log_size_mb": max_mb})
    return SimpleNamespace(config=config, stop_event=threading.Event())


class UploaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.batches = Path(self.tmp) / "batches"
        self.batches.mkdir()
        self.azure = FakeAzure()
        self.addCleanup(self.azure.server_close)
        self.addCleanup(self.azure.shutdown)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in ("IDENTITY_ENDPOINT", "IMDS_ENDPOINT", "http_proxy", "HTTP_PROXY"):
            os.environ.pop(var, None)
        imds = mock.patch("utils.azure_blob.IMDS_TOKEN_URL", f"{self.azure.url}/token")
        imds.start()
        self.addCleanup(imds.stop)

    def uploader(self, **upload):
        uploader = Uploader(make_controller(self.tmp, account_url=self.azure.url, **upload))
        uploader.host = "vm1"
        return uploader

    def package(self, name, data=b"x"):
        path = self.batches / name
        path.write_bytes(data)
        return path

    def requests(self, method):
        return [r for r in self.azure.requests if r[0] == method]

    def test_uploads_each_sealed_package_once_to_the_planned_path(self):
        new = self.package("aod_quick_latency_1796849752122015744.tar.zst", b"one")
        legacy = self.package("aod_quick_1796800000000000001.tar.zst", b"two")
        self.package("aod_quick_latency_3.tar.zst.part")
        (self.batches / "aod_quick_latency_4").mkdir()
        uploader = self.uploader(client_id="cid")

        self.assertEqual(uploader.upload_pending(), 2)
        self.assertEqual(self.azure.blobs, {
            "aodv2/v1/vm1/2026-12-09/205552Z-latency-1796849752122015744.tar.zst": b"one",
            "aodv2/v1/vm1/2026-12-09/070640Z-unknown-1796800000000000001.tar.zst": b"two",
        })
        self.assertTrue(uploaded_marker(new).exists() and uploaded_marker(legacy).exists())
        self.assertEqual(uploader.upload_pending(), 0)

        (token_request,) = self.requests("GET")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(token_request[1]).query)
        self.assertEqual(query["client_id"], ["cid"])
        self.assertEqual(token_request[2]["Metadata"], "true")
        put_headers = self.requests("PUT")[0][2]
        self.assertEqual(put_headers["Authorization"], "Bearer tok")
        self.assertEqual(put_headers["If-None-Match"], "*")
        self.assertEqual(put_headers["x-ms-blob-type"], "BlockBlob")

    def test_existing_blob_counts_as_uploaded(self):
        package = self.package("aod_quick_latency_1796849752122015744.tar.zst")
        self.azure.blobs["aodv2/v1/vm1/2026-12-09/205552Z-latency-1796849752122015744.tar.zst"] = b"x"

        self.assertEqual(self.uploader().upload_pending(), 0)
        self.assertTrue(uploaded_marker(package).exists())

    def test_azure_error_stops_the_pass_and_is_retried(self):
        package = self.package("aod_quick_latency_1.tar.zst")
        uploader = self.uploader()
        self.azure.fail = (403, "AuthorizationPermissionMismatch")

        with self.assertRaises(AzureError) as raised:
            uploader.upload_pending()
        self.assertEqual((raised.exception.status, raised.exception.code), (403, "AuthorizationPermissionMismatch"))
        self.assertFalse(uploaded_marker(package).exists())

        self.azure.fail = None
        self.assertEqual(uploader.upload_pending(), 1)
        self.assertTrue(uploaded_marker(package).exists())

    def test_oversized_or_unreadable_package_does_not_block_others(self):
        big = self.package("aod_quick_latency_1.tar.zst", b"x" * (1024 * 1024 + 1))
        (self.batches / "aod_quick_latency_2.tar.zst").mkdir()  # cannot be read as a file
        good = self.package("aod_quick_latency_3.tar.zst")
        uploader = self.uploader(max_package_size_mb=1)

        self.assertEqual(uploader.upload_pending(), 1)
        self.assertEqual(len(self.requests("PUT")), 1)
        self.assertTrue(uploaded_marker(good).exists())
        self.assertTrue(big.exists())
        self.assertFalse(uploaded_marker(big).exists())

        self.assertEqual(uploader.upload_pending(), 0)
        self.assertEqual(len(self.requests("PUT")), 1)

    def test_hourly_limit_holds_packages_for_a_later_hour(self):
        packages = [self.package(f"aod_quick_latency_{i}.tar.zst") for i in (1, 2, 3)]
        uploader = self.uploader(max_uploads_per_hour=2)

        self.assertEqual(uploader.upload_pending(), 2)
        self.assertEqual(uploader.upload_pending(), 0)
        self.assertEqual(len(self.requests("PUT")), 2)
        self.assertFalse(uploaded_marker(packages[2]).exists())

        uploader._requests = deque(t - 3601 for t in uploader._requests)
        self.assertEqual(uploader.upload_pending(), 1)
        self.assertTrue(uploaded_marker(packages[2]).exists())

    def test_failed_requests_count_toward_the_hourly_limit(self):
        self.package("aod_quick_latency_1.tar.zst")
        uploader = self.uploader(max_uploads_per_hour=2)
        self.azure.fail = (403, "AuthorizationPermissionMismatch")

        for _ in range(2):
            with self.assertRaises(AzureError):
                uploader.upload_pending()
        self.assertEqual(uploader.upload_pending(), 0)
        self.assertEqual(len(self.requests("PUT")), 2)

    def test_waiting_packages_go_oldest_first_whatever_the_anomaly_type(self):
        newer_error = self.package("aod_quick_error_2000.tar.zst")
        older_latency = self.package("aod_quick_latency_1000.tar.zst")
        uploader = self.uploader(max_uploads_per_hour=1)

        self.assertEqual(uploader.upload_pending(), 1)
        self.assertTrue(uploaded_marker(older_latency).exists())
        self.assertFalse(uploaded_marker(newer_error).exists())

    def test_hitting_the_limit_during_an_outage_is_not_reported_as_recovery(self):
        self.package("aod_quick_latency_1.tar.zst")
        uploader = self.uploader(max_uploads_per_hour=1, interval_sec=0.05)
        self.azure.fail = (403, "AuthorizationPermissionMismatch")

        with self.assertLogs(level="INFO") as logs:
            thread = threading.Thread(target=uploader.run)
            thread.start()
            time.sleep(0.5)
            uploader.controller.stop_event.set()
            thread.join()

        messages = "\n".join(logs.output)
        self.assertIn("Upload failed", messages)
        self.assertNotIn("Upload recovered", messages)
        self.assertEqual(len(self.requests("PUT")), 1)

    def test_slow_identity_endpoint_stops_the_pass_without_skipping_packages(self):
        packages = [self.package(f"aod_quick_latency_{i}.tar.zst") for i in (1, 2)]
        uploader = self.uploader()
        self.azure.stall_token = True

        with mock.patch("utils.azure_blob.TOKEN_TIMEOUT_SEC", 0.2), self.assertRaises(AzureError):
            uploader.upload_pending()

        self.azure.stall_token = False
        self.assertEqual(uploader.upload_pending(), 2)
        self.assertTrue(all(uploaded_marker(p).exists() for p in packages))

    def arc(self, key_dir):
        key_file = Path(self.tmp) / "tokens" / "machine.key"
        key_file.parent.mkdir()
        key_file.write_text("secret")
        self.azure.arc_key, self.azure.arc_key_file = "secret", str(key_file)
        os.environ["IDENTITY_ENDPOINT"] = f"{self.azure.url}/arc/token"
        os.environ["IMDS_ENDPOINT"] = self.azure.url
        return mock.patch("utils.azure_blob.ARC_KEY_DIR", key_dir)

    def test_arc_answers_the_key_file_challenge(self):
        self.package("aod_quick_latency_1.tar.zst")
        with self.arc(str(Path(self.tmp) / "tokens")):
            self.assertEqual(self.uploader().upload_pending(), 1)

        first, second = self.requests("GET")
        self.assertTrue(first[1].startswith("/arc/token?api-version=2020-06-01"))
        self.assertIsNone(first[2].get("Authorization"))
        self.assertEqual(second[2]["Authorization"], "Basic secret")

    def test_arc_rejects_a_key_file_outside_the_agent_directory(self):
        self.package("aod_quick_latency_1.tar.zst")
        with self.arc("/var/opt/azcmagent/tokens"), self.assertRaises(AzureError):
            self.uploader().upload_pending()
        self.assertEqual(len(self.requests("GET")), 1)
        self.assertEqual(self.requests("PUT"), [])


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

    def test_rejects_package_size_beyond_a_single_request(self):
        for size in (0, 5001):
            with self.assertRaises(ValueError):
                self.load({"enabled": False, "max_package_size_mb": size})


if __name__ == "__main__":
    unittest.main()
