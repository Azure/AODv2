"""Exercise the real manager, collector and launcher without a cluster or root."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

AKS = Path(__file__).resolve().parents[2] / "deploy_aks"
DEPLOYMENT = AKS / "deployment"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    # Only allow these local utilities and the test doubles, never a real kubectl,
    # systemctl, mount or unshare, even if the developer has cluster access.
    for tool in ("cat", "grep", "jq", "wc", "timeout"):
        binary = shutil.which(tool)
        assert binary, f"Install {tool} to run the AKS script tests"
        (tmp_path / tool).symlink_to(binary)
    (tmp_path / "sh").symlink_to("/bin/sh")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("NODE_NAME", "node-a")
    return tmp_path


def stub(name, body):
    path = Path(name)
    path.write_text("#!/bin/bash\nset -euo pipefail\n" + body)
    path.chmod(0o700)


def run(*args, expected=0):
    result = subprocess.run(args, text=True, capture_output=True, timeout=10)
    if expected is None:
        assert result.returncode != 0, result.stdout
    else:
        assert result.returncode == expected, result.stdout + result.stderr
    return result


def pod(node, owner="ds"):
    return {
        "metadata": {
            "name": f"pod-{node}",
            "ownerReferences": [{"controller": True, "uid": owner}],
        },
        "spec": {"nodeName": node},
        "status": {
            "phase": "Running",
            "containerStatuses": [{"name": "collector", "ready": True}],
        },
    }


@pytest.fixture
def cluster(lab):
    Path("config").write_text('{"metadata":{"resourceVersion":"1"}}')
    Path("calls").touch()
    stub(
        "kubectl",
        """
[[ "$1 $2 $3 $4" == "--context lab --namespace collectors" ]]
shift 4
case "$1 $2" in
    "get ds/aodv2")
        echo '{"metadata":{"uid":"ds"},"status":{"desiredNumberScheduled":2}}' ;;
    "get configmap/aodv2-state") cat config ;;
    "get pods") cat pods ;;
    "patch configmap/aodv2-state")
        [[ $3 == --type=json && $4 == -p ]]
        jq -e --argjson patch "$5" '
            select($patch[0] == {op:"test",path:"/metadata/resourceVersion",
                                 value:.metadata.resourceVersion}) |
            select($patch[1].op == "add" and $patch[1].path == "/data") |
            .data = $patch[1].value' config > patched
        cat patched > config
        cat config ;;
    "exec pod-"*)
        [[ "${*:3:5}" == "-c collector -- /bin/sh /opt/aodv2/lifecycle/collector_state.sh" ]]
        [[ $8 == apply ]]
        echo "$2 $9" >> calls
        if [[ -f conflict ]]; then cat conflict > config; fi
        [[ $2 != "${FAIL_POD:-}" ]] ;;
    *) echo "Unexpected kubectl arguments: $*" >&2; exit 2 ;;
esac
""",
    )
    return [pod("node-a"), pod("node-b"), pod("node-a", owner="another-ds")]


def manage(pods, action, *options, expected=0):
    Path("pods").write_text(json.dumps({"items": pods}))
    Path("calls").write_text("")
    return run(
        "/bin/bash",
        DEPLOYMENT / "aod_manager.sh",
        action,
        "lab",
        "collectors",
        *options,
        expected=expected,
    )


def test_status_aligns_headers_and_rows_for_long_names(cluster):
    cluster[0] = pod("aks-long-node-pool-name-34083098-vmss00000q")
    cluster[1]["metadata"]["name"] = "aodv2-collector-ab123"
    lines = manage(cluster, "status").stdout.splitlines()[1:]
    starts = [[m.start() for m in re.finditer(r"\S+", line)] for line in lines]
    assert starts[0] == starts[1] == starts[2]


def test_global_and_per_node_state(cluster):
    result = manage(cluster, "status")
    assert result.stdout.splitlines()[2].split()[2:] == ["idle", "Running", "Ready"]
    assert "data" not in json.loads(Path("config").read_text())
    assert not Path("calls").read_text()

    manage(cluster, "start")
    assert sorted(Path("calls").read_text().splitlines()) == [
        "pod-node-a running",
        "pod-node-b running",
    ]
    manage(cluster, "stop", "--node", "node-a")
    assert Path("calls").read_text() == "pod-node-a idle\n"
    assert json.loads(Path("config").read_text())["data"] == {
        "default": "running",
        "node-a": "idle",
    }
    cluster[1]["status"]["containerStatuses"][0]["ready"] = False
    result = manage(cluster, "status")
    assert [line.split() for line in result.stdout.splitlines()[1:]] == [
        ["NODE", "POD", "AOD_TARGET", "POD_PHASE", "COLLECTOR_READINESS"],
        ["node-a", "pod-node-a", "idle", "Running", "Ready"],
        ["node-b", "pod-node-b", "running", "Running", "NotReady"],
    ]
    assert not Path("calls").read_text()
    manage(cluster, "start")
    assert json.loads(Path("config").read_text())["data"] == {"default": "running"}
    manage(cluster, "stop")
    assert json.loads(Path("config").read_text())["data"] == {"default": "idle"}
    assert sorted(Path("calls").read_text().splitlines()) == [
        "pod-node-a idle",
        "pod-node-b idle",
    ]


@pytest.mark.parametrize("options", [("--node",), ("--node", ""), ("--all", "a")])
def test_invalid_arguments_do_not_save_state(cluster, options):
    manage(cluster, "start", *options, expected=2)
    assert "data" not in json.loads(Path("config").read_text())


def test_missing_node_saves_override_without_touching_other_pods(cluster):
    result = manage(cluster, "start", "--node", "absent", expected=1)
    assert "no collector pod" in result.stderr
    assert json.loads(Path("config").read_text())["data"]["absent"] == "running"
    assert not Path("calls").read_text()


def test_ambiguous_collector_prevents_exec(cluster):
    duplicate = pod("node-a")
    duplicate["metadata"]["name"] = "replacement"
    result = manage([*cluster, duplicate], "start", expected=None)
    assert "Multiple collectors" in result.stderr
    assert not Path("calls").read_text()


def test_partial_failure_is_reported(cluster, monkeypatch):
    monkeypatch.setenv("FAIL_POD", "pod-node-b")
    result = manage(cluster, "stop", expected=1)
    assert "node-b" in result.stderr
    assert "pod-node-a idle" in Path("calls").read_text()


def test_pending_collector_does_not_block_other_nodes(cluster):
    cluster[0]["status"] = {"phase": "Pending"}
    result = manage(cluster, "start", expected=1)
    assert "Pending" in result.stderr
    assert Path("calls").read_text() == "pod-node-b running\n"


def test_intervening_stop_is_reported_not_overwritten(cluster):
    Path("conflict").write_text('{"data":{"default":"idle"}}')
    result = manage(cluster, "start", "--node", "node-a", expected=1)
    assert "Saved state changed" in result.stderr
    assert json.loads(Path("config").read_text())["data"] == {"default": "idle"}


@pytest.fixture
def collector(lab):
    script = (DEPLOYMENT / "collector_state.sh").read_text()
    Path("collector.sh").write_text(script.replace("/etc/aodv2-state", str(lab)))
    stub(
        "systemctl",
        """
case "$1" in
    is-system-running) exit 0 ;;
    start) echo active > actual ;;
    stop) echo inactive > actual ;;
    show) cat actual ;;
    *) exit 2 ;;
esac
""",
    )
    return Path("actual")


def test_startup_and_read_only_probe(collector):
    run("/bin/sh", "collector.sh", "startup")
    assert collector.read_text().strip() == "inactive"
    Path("default").write_text("running")
    run("/bin/sh", "collector.sh", "startup")
    assert collector.read_text().strip() == "active"
    Path("node-a").write_text("idle")
    run("/bin/sh", "collector.sh", "check", expected=1)
    assert collector.read_text().strip() == "active"
    run("/bin/sh", "collector.sh", "startup")
    assert collector.read_text().strip() == "inactive"
    run("/bin/sh", "collector.sh", "check")


def test_apply_does_not_wait_for_projection(collector):
    Path("node-a").write_text("idle")
    run("/bin/sh", "collector.sh", "apply", "running")
    assert collector.read_text().strip() == "active"
    Path("node-a").write_text("invalid")
    result = run("/bin/sh", "collector.sh", "startup", expected=1)
    assert "Invalid state" in result.stderr
    assert collector.read_text().strip() == "active"


SCOPE = (
    "/kubepods.slice/kubepods-burstable.slice/cri-containerd-" + "a" * 64 + ".scope"
)


@pytest.fixture
def launcher(lab, monkeypatch):
    # Run the real launcher against a private filesystem, simulating PID 1.
    script = (AKS / "image/entrypoint.sh").read_text().replace('"$$"', '"1"')
    for path in (
        "/proc/1/cgroup",
        "/sys/fs/cgroup",
        "/etc/aodv2/config.yaml",
        "/run/aodv2-console",
        "/usr/lib/systemd/systemd",
    ):
        script = script.replace(path, str(lab) + path)
        (lab / path.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
    Path("launcher.sh").write_text(script)
    Path("etc/aodv2/config.yaml").touch()
    monkeypatch.setenv("AOD_CONFIG", str(lab / "etc/aodv2/config.yaml"))
    Path("proc/1/cgroup").write_text("0::" + SCOPE)
    root = lab / "sys/fs/cgroup"
    scope = root / SCOPE.lstrip("/")
    scope.mkdir(parents=True)
    (scope / "cgroup.procs").write_text("1\n")
    stub(
        "findmnt",
        """
case "$5" in
    PROPAGATION) echo private ;;
    FSTYPE) echo tmpfs ;;
    FSTYPE,PROPAGATION,FSROOT) echo "${LAYOUT:-cgroup2 private /}" ;;
    *) exit 2 ;;
esac
""",
    )
    stub(
        "mount",
        """
echo "$*" >> mounts
if [[ $1 == --bind ]]; then cat "$2/cgroup.procs" > "$3/cgroup.procs"; fi
""",
    )
    stub(
        "unshare",
        """
[[ $1 == --cgroup ]]
shift
echo '0::/' > proc/1/cgroup
exec "$@"
""",
    )
    stub("mkfifo", ': > "$1"')
    stub("usr/lib/systemd/systemd", 'echo "$*" > boot')
    return scope


@pytest.mark.parametrize("private", [True, False])
def test_launcher_boots_only_with_private_root(launcher, private):
    root = Path("sys/fs/cgroup").resolve()
    if private:
        Path("proc/1/cgroup").write_text("0::/")
        (root / "cgroup.procs").write_text("1\n")
    run("/bin/sh", "launcher.sh")
    mounts = Path("mounts").read_text().splitlines()
    assert mounts[:-1] == ([] if private else [f"--bind {launcher} {root}"])
    assert mounts[-1].endswith("bpf /sys/fs/bpf")
    assert Path("boot").read_text().strip() == "--unit=slices.target"


@pytest.mark.parametrize("failure", ["path", "shared", "membership", "missing-root"])
def test_launcher_rejects_unsupported_cgroups(launcher, monkeypatch, failure):
    if failure == "path":
        Path("proc/1/cgroup").write_text("0::/system.slice")
    elif failure == "shared":
        monkeypatch.setenv("LAYOUT", "cgroup2 shared /")
    elif failure == "membership":
        (launcher / "cgroup.procs").write_text("11\n")
    else:
        Path("proc/1/cgroup").write_text("0::/")
    run("/bin/sh", "launcher.sh", expected=1)
    assert not Path("mounts").exists()
    assert not Path("boot").exists()


def test_namespace_failure_does_not_boot_systemd(launcher):
    stub("unshare", "exit 42")
    run("/bin/sh", "launcher.sh", expected=42)
    assert not Path("boot").exists()
