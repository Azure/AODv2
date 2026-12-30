"""Exercise the real launcher and readiness check without a cluster or root."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

AKS = Path(__file__).resolve().parents[2] / "deploy_aks"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    # Only allow these local utilities and the test doubles, never a real kubectl,
    # systemctl, mount or unshare, even if the developer has cluster access.
    for tool in ("cat", "grep", "install"):
        binary = shutil.which(tool)
        assert binary, f"Install {tool} to run the AKS script tests"
        (tmp_path / tool).symlink_to(binary)
    (tmp_path / "sh").symlink_to("/bin/sh")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    return tmp_path


def stub(name, body):
    path = Path(name)
    path.write_text("#!/bin/bash\nset -euo pipefail\n" + body)
    path.chmod(0o700)


def run(*args, expected=0):
    result = subprocess.run(args, text=True, capture_output=True, timeout=10)
    assert result.returncode == expected, result.stdout + result.stderr
    return result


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
        "/run/systemd/system",
        "/usr/lib/systemd/systemd",
    ):
        script = script.replace(path, str(lab) + path)
        (lab / path.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
    Path("launcher.sh").write_text(script)
    Path("etc/aodv2/config.yaml").touch()
    monkeypatch.setenv("AOD_CONFIG", str(lab / "etc/aodv2/config.yaml"))
    monkeypatch.setenv("AOD_SERVICE", "stop")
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
    drop_in = Path("run/systemd/system/aodv2.service.d/container.conf")
    assert "Before=shutdown.target" in drop_in.read_text()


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


@pytest.mark.parametrize(
    "service, unit", [("start", "aodv2.service"), ("stop", "slices.target")]
)
def test_service_setting_selects_what_boots(launcher, monkeypatch, service, unit):
    monkeypatch.setenv("AOD_SERVICE", service)
    run("/bin/sh", "launcher.sh")
    assert Path("boot").read_text().strip() == f"--unit={unit}"


@pytest.mark.parametrize("service", ["", "running"])
def test_invalid_service_setting_warns_once_and_stays_idle(
    launcher, monkeypatch, service
):
    monkeypatch.setenv("AOD_SERVICE", service)
    result = run("/bin/sh", "launcher.sh")
    assert result.stderr.count("Defaulting to stop") == 1
    assert Path("boot").read_text().strip() == "--unit=slices.target"


@pytest.mark.parametrize(
    "service, active, ready",
    [
        ("start", True, True),
        ("start", False, False),
        ("stop", False, True),
        ("stop", True, True),
        ("running", False, False),
    ],
)
def test_readiness_matches_service_setting(lab, monkeypatch, service, active, ready):
    daemonset = yaml.safe_load((AKS / "deployment/daemonset.yaml").read_text())
    collector = daemonset["spec"]["template"]["spec"]["containers"][0]
    stub("systemctl", f'[[ "$*" == "is-active --quiet aodv2" ]] && {str(active).lower()}')
    monkeypatch.setenv("AOD_SERVICE", service)
    command = collector["readinessProbe"]["exec"]["command"]
    result = subprocess.run(command, capture_output=True, timeout=10)
    assert (result.returncode == 0) is ready
