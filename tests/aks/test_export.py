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
from utils.anomaly_type import PROTOCOL_SPEC, AnomalyType, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy_aks" / "log_export"))
import export_logs


class TestExport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.nodes = ["node-a", "node-b"]
        self.pod_phases = {}
        self.extra_pods = []
        self.desired = len(self.nodes)
        self.args = SimpleNamespace(
            namespace="test", context=None, nodes=None, start=10, end=20, output=self.root / "export"
        )
        self.real_run = subprocess.run
        self.truncate = False
        for node in self.nodes:
            (self.root / node).mkdir()

    def kubectl(self, cmd, **kwargs):
        if cmd[0] in ("tar", "zstd"):
            return self.real_run(cmd, **kwargs)
        self.assertEqual(cmd[:3], ["kubectl", "-n", "test"])
        args = cmd[3:]
        if self.args.context is not None:
            self.assertEqual(args[:2], ["--context", self.args.context])
            args = args[2:]
        if args[:2] == ["get", "ds"]:
            doc = {"metadata": {"uid": "ds"}, "status": {"desiredNumberScheduled": self.desired}}
        elif args[:2] == ["get", "pods"]:
            doc = {"items": [{
                "metadata": {"name": node + "-pod", "ownerReferences": [{"uid": "ds", "controller": True}]},
                "spec": {"nodeName": node}, "status": {"phase": self.pod_phases.get(node, "Running")},
            } for node in self.nodes]}
            doc["items"].extend(self.extra_pods)
        else:
            self.assertEqual(args[0], "exec")
            directory = self.root / args[1].removesuffix("-pod")
            separator = args.index("--")
            remote = args[separator + 1:]
            if remote[0] == "python3":
                self.assertIn("-i", args[:separator])
                self.assertEqual(remote[1:], ["-", export_logs.REMOTE_BUNDLE_DIR])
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

    def run_cli(self, *options):
        argv = ["export_logs.py", "--namespace", "test", "--output", str(self.args.output), *options]
        with patch.object(sys, "argv", argv), patch("os.umask"), patch("subprocess.run", side_effect=self.kubectl):
            return export_logs.main()

    def test_cli_optional_time_bounds(self):
        node = self.root / "node-a"
        stage = node / "aod_quick_0_nfs_error"
        stage.mkdir()
        quick = Path(LogCollector._bundle_quick_actions(str(stage)))
        capture = node / "aod_capture_1000000000_nfs_latency.tar.zst"
        capture.write_bytes(quick.read_bytes())
        cutoff = "1970-01-01T00:00:01Z"
        for options, expected in [
            ([], {quick.name, capture.name}),
            (["--start", cutoff], {capture.name}),
            (["--end", cutoff], {quick.name}),
        ]:
            with self.subTest(options=options):
                self.args.output = self.root / ("export" + "".join(options))
                self.assertEqual(self.run_cli("--node", "node-a", *options), 0)
                self.assertEqual({p.name for p in (self.args.output / "node-a").iterdir()}, expected)

    def test_cli_uses_explicit_context_for_discovery_listing_and_copy(self):
        self.args.context = "incident-cluster"
        stage = self.root / "node-a" / "aod_quick_10_nfs_error"
        stage.mkdir()
        (stage / "mounts.log").write_bytes(b"test mount")
        archive = Path(LogCollector._bundle_quick_actions(str(stage)))
        self.assertEqual(self.run_cli("--context", self.args.context), 0)
        self.assertEqual((self.args.output / "node-a" / archive.name).read_bytes(), archive.read_bytes())

    def test_cli_rejects_empty_context_instead_of_using_current_context(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as result:
            self.run_cli("--context", "")
        self.assertEqual(result.exception.code, 2)
        self.assertIn("--context must not be empty", err.getvalue())

    def test_cli_exports_only_requested_nodes_once(self):
        self.nodes.append("node-c")
        (self.root / "node-c").mkdir()
        self.desired = len(self.nodes)
        self.assertEqual(self.run_cli("--nodes", "node-c", "node-a", "--node", "node-a"), 0)
        self.assertEqual({p.name for p in self.args.output.iterdir()}, {"node-a", "node-c"})

    def test_cli_reports_missing_requested_node_and_exports_available_node(self):
        stage = self.root / "node-b" / "aod_quick_10_nfs_error"
        stage.mkdir()
        (stage / "mounts.log").write_bytes(b"available node")
        archive = Path(LogCollector._bundle_quick_actions(str(stage)))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_cli("--nodes", "node-b", "missing-node"), 0)
        self.assertIn("missing-node: skipping: no AODv2 collector pod found", err.getvalue())
        self.assertEqual({p.name for p in self.args.output.iterdir()}, {"node-b"})
        self.assertEqual((self.args.output / "node-b" / archive.name).read_bytes(), archive.read_bytes())

    def test_cli_reports_why_each_unusable_node_cannot_be_exported(self):
        self.pod_phases["node-a"] = "Pending"
        self.nodes.append("node-c")
        for name in ("second", "third"):
            self.extra_pods.append({
                "metadata": {"name": name, "ownerReferences": [{"uid": "ds", "controller": True}]},
                "spec": {"nodeName": "node-c"}, "status": {"phase": "Running"},
            })
        self.desired = 3
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_cli(), 0)
        self.assertIn("node-a: skipping: AODv2 pod node-a-pod is not running (phase: Pending)", err.getvalue())
        self.assertIn("node-c: skipping: multiple AODv2 collector pods match this node", err.getvalue())
        self.assertEqual({p.name for p in self.args.output.iterdir()}, {"node-b"})

    def test_rollout_silently_skips_old_pod_and_uses_replacement(self):
        for node in self.nodes:
            self.extra_pods.append({
                "metadata": {"name": f"{node}-old", "deletionTimestamp": "2026-04-01T10:00:00Z",
                             "ownerReferences": [{"uid": "ds", "controller": True}]},
                "spec": {"nodeName": node},
            })
        self.extra_pods.append({"metadata": {"name": "unrelated"}, "spec": {"nodeName": "node-a"}})
        self.extra_pods.append({"metadata": {"name": "unscheduled"}, "spec": {}})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_cli("--node", "node-a"), 0)
        self.assertEqual(err.getvalue(), "")
        self.assertTrue((self.args.output / "node-a").is_dir())

    def test_rollout_names_terminating_collector_only_on_node_without_replacement(self):
        self.nodes = []
        for node in ("node-a", "node-b"):
            self.extra_pods.append({
                "metadata": {"name": f"{node}-old", "deletionTimestamp": "2026-04-01T10:00:00Z",
                             "ownerReferences": [{"uid": "ds", "controller": True}]},
                "spec": {"nodeName": node}, "status": {"phase": "Running"},
            })
        self.extra_pods.append({
            "metadata": {"name": "node-b-pod", "ownerReferences": [{"uid": "ds", "controller": True}]},
            "spec": {"nodeName": "node-b"}, "status": {"phase": "Running"},
        })
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_cli("--nodes", "node-a", "node-b"), 0)
        self.assertIn("node-a: skipping: AODv2 pod node-a-old is marked for deletion; no replacement found",
                      err.getvalue())
        self.assertNotIn("node-b", err.getvalue())
        self.assertEqual({p.name for p in self.args.output.iterdir()}, {"node-b"})

    def test_cli_reports_no_collector_without_creating_output(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_cli("--node", "missing-node"), 1)
        self.assertIn("missing-node: skipping: no AODv2 collector pod found", err.getvalue())
        self.assertIn("no usable AODv2 collector pods", err.getvalue())
        self.assertFalse(self.args.output.exists())

    def test_cli_fails_without_creating_output_when_all_discovered_collectors_are_unusable(self):
        self.pod_phases = {node: "Pending" for node in self.nodes}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_cli(), 1)
        self.assertIn("no usable AODv2 collector pods", err.getvalue())
        self.assertFalse(self.args.output.exists())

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

    def test_detection_time_from_every_bundle_name_form(self):
        labels = [f"{p.value}_{a.value}" for p, anomalies in PROTOCOL_SPEC.items() for a in anomalies]
        full_system = [f"aod_{a.value}" for a in (AnomalyType.SNAPSHOT, AnomalyType.SHUTDOWN)]
        names = [f"aod_quick_12_{label}.tar.zst" for label in labels + full_system]
        names += [f"aod_capture_12_{label}.tar.zst" for label in labels]
        names += [f"aod_capture_12_{s}_{p.value}.tar.zst" for s in full_system for p in PROTOCOL_SPEC]
        self.assertEqual(len(names), 22)
        self.assertEqual({export_logs.parse_bundle_detection_time_ns(name) for name in names}, {12})
        for name in ("aod_quick_12_nfs_error.tar.zst.partial", "aod_quick_12_nfs_error",
                     "other_12_nfs_error.tar.zst", "aod_quick_nfs_error.tar.zst", "aod_quick_12_nfs.tar.zst"):
            self.assertIsNone(export_logs.parse_bundle_detection_time_ns(name), name)

    def test_truncated_copy_fails_without_final_or_partial_file(self):
        self.truncate = True
        node = self.nodes[0]
        self.args.nodes = [node]
        (self.root / node / "aod_quick_10_nfs_error.tar.zst").write_bytes(b"full archive")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_export(), 1)
        self.assertIn("size does not match", err.getvalue())
        self.assertEqual(list(self.args.output.glob("*/*")), [])

    def test_export_smb_io_and_snapshot_bundles(self):
        node = self.nodes[0]
        self.args.nodes = [node]
        batches = self.root / node
        stage = batches / "aod_quick_10_smb_latency"
        stage.mkdir()
        quick = Path(LogCollector._bundle_quick_actions(str(stage)))
        names = {quick.name, "aod_capture_11_smb_error.tar.zst", "aod_quick_12_io_error.tar.zst",
                 "aod_capture_13_io_error.tar.zst", "aod_capture_14_aod_snapshot_smb.tar.zst"}
        for name in names - {quick.name}:
            (batches / name).write_bytes(quick.read_bytes())
        (batches / "other_15_smb_error.tar.zst").touch()
        (batches / "aod_quick_20_smb_latency.tar.zst").touch()
        self.assertEqual(self.run_export(), 0)
        self.assertEqual({p.name for p in (self.args.output / node).iterdir()}, names)

    def test_export_succeeds_with_fewer_collectors_than_daemonset_desires(self):
        self.nodes.pop()
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_export(), 0)
        self.assertIn("node-a: 0 completed archives", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_missing_batches_reports_no_logs_and_continues(self):
        batches = self.root / "node-a"
        batches.rmdir()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.run_export(), 0)
        self.assertIn("node-a: no logs available", out.getvalue())
        self.assertIn("node-b: 0 completed archives in window", out.getvalue())
        self.assertFalse(batches.exists())

    def test_batches_path_is_a_file_not_a_missing_directory(self):
        batches = self.root / "node-a"
        batches.rmdir()
        batches.touch()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_export(), 1)
        self.assertIn("node-a: export incomplete", err.getvalue())

    def test_incomplete_remote_archive_is_not_published_even_if_copy_size_matches(self):
        node = self.nodes[0]
        self.args.nodes = [node]
        stage = self.root / node / "aod_quick_12_nfs_error"
        stage.mkdir()
        (stage / "mounts.log").write_bytes(b"test mount")
        archive = Path(LogCollector._bundle_quick_actions(str(stage)))
        archive.write_bytes(archive.read_bytes()[:-1])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_export(), 1)
        self.assertIn("export incomplete", err.getvalue())
        self.assertEqual(list(self.args.output.glob("*/*")), [])
