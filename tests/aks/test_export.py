import contextlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import zstandard

from LogCollector import LogCollector
from handlers.TcpdumpCapture import TcpdumpCapture
from utils.anomaly_type import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy_aks"))
import export_logs


class TestExport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.nodes = ["node-a", "node-b"]
        self.desired = len(self.nodes)
        self.args = SimpleNamespace(
            namespace="test", node=None, start=10, end=20, output=self.root / "export"
        )
        self.real_run = subprocess.run
        self.truncate = False
        for node in self.nodes:
            (self.root / node).mkdir()

    def kubectl(self, cmd, **kwargs):
        if cmd[0] in ("tar", "zstd"):
            return self.real_run(cmd, **kwargs)
        self.assertEqual(cmd[:3], ["kubectl", "-n", "test"])
        if cmd[3:5] == ["get", "ds"]:
            doc = {"metadata": {"uid": "ds"}, "status": {"desiredNumberScheduled": self.desired}}
        elif cmd[3:5] == ["get", "pods"]:
            doc = {"items": [{
                "metadata": {"name": node + "-pod", "ownerReferences": [{"uid": "ds", "controller": True}]},
                "spec": {"nodeName": node}, "status": {"phase": "Running"},
            } for node in self.nodes]}
        else:
            self.assertEqual(cmd[3], "exec")
            directory = self.root / cmd[4].removesuffix("-pod")
            remote = cmd[8:]
            if remote[0] == "python3":
                return self.real_run([sys.executable, *remote[1:-1], directory], **kwargs)
            self.assertEqual(remote[0], "cat")
            if self.truncate:
                kwargs["stdout"].write(b"x")
                return subprocess.CompletedProcess(cmd, 0)
            return self.real_run(["cat", directory / Path(remote[1]).name], **kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(doc).encode())

    def run_export(self):
        with patch("subprocess.run", side_effect=self.kubectl):
            return export_logs.export(self.args)

    def test_quick_and_capture_bundles_by_node_and_half_open_window(self):
        a, b = [self.root / n for n in self.nodes]
        stage = a / "aod_quick_10_nfs_error"
        stage.mkdir()
        (stage / "mounts.log").write_bytes(b"node-a mounts")
        quick = Path(LogCollector._bundle_quick_actions(str(stage)))
        live = b / "captures"
        live.mkdir()
        (live / "cap.pcap").write_bytes(b"example capture")
        cap = TcpdumpCapture(Protocol.NFS, [], str(live), str(b))
        capture = Path(cap._bundle("19_nfs_latency"))
        (b / "aod_quick_20_nfs_error.tar.zst").touch()
        (a / "aod_capture_11_nfs_latency.tar.zst.partial").touch()
        self.assertEqual(self.run_export(), 0)
        files = sorted(self.args.output.glob("*/*"))
        for exported, source, contents in zip(
            files, [quick, capture], [b"node-a mounts", b"example capture"], strict=True
        ):
            self.assertEqual(exported.relative_to(self.args.output), source.relative_to(self.root))
            self.assertEqual(exported.read_bytes(), source.read_bytes())
            with exported.open("rb") as f, zstandard.ZstdDecompressor().stream_reader(f) as reader:
                with tarfile.open(fileobj=reader, mode="r|") as archive:
                    self.assertEqual([archive.extractfile(m).read() for m in archive if m.isfile()], [contents])
        self.assertEqual(os.stat(self.args.output).st_mode & 0o777, 0o700)

    def test_truncated_copy_fails_without_final_or_partial_file(self):
        self.truncate = True
        self.args.node = self.nodes[0]
        (self.root / self.args.node / "aod_quick_10_nfs_error.tar.zst").write_bytes(b"full archive")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_export(), 1)
        self.assertIn("size does not match", err.getvalue())
        self.assertEqual(list(self.args.output.glob("*/*")), [])

    def test_no_matches_distinct_from_missing_collector(self):
        self.nodes.pop()
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_export(), 1)
        self.assertIn("node-a: 0 completed archives", out.getvalue())
        self.assertIn("Incomplete coverage", err.getvalue())

    def test_incomplete_remote_archive_is_not_published_even_if_copy_size_matches(self):
        self.args.node = self.nodes[0]
        stage = self.root / self.args.node / "aod_quick_12_nfs_error"
        stage.mkdir()
        (stage / "mounts.log").write_bytes(b"test mount")
        archive = Path(LogCollector._bundle_quick_actions(str(stage)))
        archive.write_bytes(archive.read_bytes()[:-1])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_export(), 1)
        self.assertIn("export incomplete", err.getvalue())
        self.assertEqual(list(self.args.output.glob("*/*")), [])
