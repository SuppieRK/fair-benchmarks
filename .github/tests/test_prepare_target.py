"""Exercise the installed, unprivileged persistent-target preparation command."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/prepare-benchmark-target.py"


@pytest.fixture
def prepare(tmp_path, monkeypatch, request):
    import runpy

    command = runpy.run_path(str(SCRIPT))["prepare"]
    checkout = tmp_path / "checkout"
    origin = tmp_path / "origin"
    workspace = tmp_path / "state"
    workspace.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", *args],
            text=True,
            env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        ).strip()

    git("init", "-q", "--object-format=" + getattr(request, "param", "sha1"), origin)
    (origin / "application").write_text("reviewed")
    git("-C", origin, "add", "application")
    git(
        "-C",
        origin,
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.test",
        "commit",
        "-qm",
        "reviewed",
    )
    revision = git("-C", origin, "rev-parse", "HEAD")
    git("clone", "-q", origin, checkout)
    # Stage from a fresh repository exactly as the managed launcher does.
    monkeypatch.setitem(command.__globals__, "source_url", lambda _: str(origin))
    return command, checkout, workspace, revision


def test_preparation_discards_stale_state_inside_the_dedicated_paths_only(prepare, tmp_path):
    command, checkout, workspace, revision = prepare
    outside = tmp_path / "sibling"
    outside.mkdir()
    (outside / "keep").write_text("preserved")
    (workspace / "other").symlink_to(outside, target_is_directory=True)
    (workspace / "previous-run").touch()
    (checkout / "application").write_text("modified")
    (checkout / "stale").touch()
    assert command(revision, "example/project", checkout, workspace) == revision
    assert (checkout / "application").read_text() == "reviewed"
    assert not (checkout / "stale").exists()
    assert list(workspace.iterdir()) == []
    assert (outside / "keep").read_text() == "preserved"


@pytest.mark.parametrize("index_entry", [b"S application", b"h application"])
def test_worker_rejects_an_index_that_omits_tracked_files(prepare, monkeypatch, index_entry):
    command, checkout, _, revision = prepare
    git = command.__globals__["git"]

    def inspect(root, *args):
        if args[0] == "ls-files":
            return index_entry + b"\0"
        return git(root, *args)

    monkeypatch.setitem(command.__globals__, "git", inspect)
    with pytest.raises(ValueError, match="tracked files"):
        command.__globals__["verify_tree"](checkout, revision)


@pytest.mark.parametrize("prepare", ["sha1", "sha256"], indirect=True)
def test_external_launcher_verifies_files_before_loading_worker(prepare):
    import shlex
    import sys

    from harness.ssh_transport import worker_command

    _, checkout, _, _ = prepare
    package = checkout / "harness"
    package.mkdir()
    worker = package / "target_worker.py"
    worker.write_text("print('verified worker')\n")
    subprocess.run(["git", "add", "harness"], cwd=checkout, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.test",
            "commit",
            "-qm",
            "test worker",
        ],
        cwd=checkout,
        check=True,
    )
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=checkout, text=True
    ).strip()
    command = shlex.split(
        worker_command(str(checkout), sys.executable, external_revision=revision)
    )[4:]
    first = subprocess.run(command, cwd=checkout, capture_output=True, check=True)
    assert first.stdout.strip() == b"verified worker"
    worker.write_text("print('modified worker')\n")
    second = subprocess.run(command, cwd=checkout, capture_output=True)
    assert second.returncode != 0
    assert not second.stdout
    assert b"differs from reviewed commit" in second.stderr


def test_preparation_refuses_a_redirected_workspace(prepare, tmp_path):
    command, checkout, workspace, revision = prepare
    other = tmp_path / "sibling"
    workspace.rename(other)
    workspace.symlink_to(other, target_is_directory=True)
    (other / "keep").touch()
    with pytest.raises(ValueError, match="dedicated"):
        command(revision, "example/project", checkout, workspace)
    assert (other / "keep").exists()


@pytest.mark.parametrize(
    ("load", "active", "unitfile", "accepted"),
    [
        ("masked", "inactive", "masked", True),
        ("not-found", "inactive", "", True),
        ("loaded", "inactive", "disabled", False),
        ("masked", "active", "masked", False),
        ("masked", "inactive", "masked-runtime", False),
    ],
)
def test_updater_quiescence_checks_every_unit(
    tmp_path, monkeypatch, load, active, unitfile, accepted
):
    from harness import target_updates

    calls = []

    def show(argv, **kwargs):
        calls.append(argv[-1])
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"ActiveState={active}\nLoadState={load}\nUnitFileState={unitfile}\n"
        )

    monkeypatch.setattr(
        target_updates.subprocess,
        "check_output",
        lambda *a, **k: "\n".join(
            f"{unit} enabled enabled" for unit in (*target_updates.APT_UNITS, "snapd.socket")
        ),
    )
    monkeypatch.setattr(target_updates.subprocess, "run", show)
    if accepted:
        target_updates.check_updates(tmp_path)
        assert {
            "apt-daily.timer",
            "apt-daily-upgrade.timer",
            "unattended-upgrades.service",
            "snapd.socket",
        } <= set(calls)
        process = tmp_path / "375"
        process.mkdir()
        (process / "cmdline").write_bytes(b"/usr/bin/python3\0/usr/bin/unattended-upgrade\0")
        with pytest.raises(ValueError, match="updater is running"):
            target_updates.check_updates(tmp_path)
    else:
        with pytest.raises(ValueError, match="update unit"):
            target_updates.check_updates(tmp_path)


@pytest.mark.parametrize("changed", ["harness/tracer_install.py", "tools/strace/usr/bin/strace"])
def test_preparation_detects_a_changed_tracer_pin_or_executable(tmp_path, changed):
    import runpy
    import shutil

    for source in (
        ".python-version",
        "harness/tracer_install.py",
        "harness/download_asset.py",
        "harness/target_updates.py",
        ".github/scripts/bootstrap-benchmark-target.sh",
        ".github/scripts/prepare-benchmark-target.py",
        ".github/scripts/install-benchmark-route.sh",
    ):
        destination = tmp_path / source
        destination.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(SCRIPT.parents[2] / source, destination)
    tracer = tmp_path / "tools/strace/usr/bin/strace"
    tracer.parent.mkdir(parents=True)
    tracer.write_bytes(b"installed tracer")
    manifest = runpy.run_path(str(SCRIPT))["installation_manifest"]
    installed = manifest(tmp_path, tmp_path / "tools")
    (tmp_path / changed).write_bytes(b"changed")
    assert manifest(tmp_path, tmp_path / "tools") != installed


def test_installation_mismatch_preserves_old_checkout_and_evidence(prepare):
    command, checkout, workspace, revision = prepare
    (workspace / "evidence").write_text("pending")

    def reject(_):
        raise ValueError("tool mismatch")

    with pytest.raises(ValueError, match="tool mismatch"):
        command(revision, "example/project", checkout, workspace, verify_installation=reject)
    assert (workspace / "evidence").read_text() == "pending"
    assert (checkout / "application").read_text() == "reviewed"


def test_worker_admission_checks_host_updates_after_verifying_tree(prepare, monkeypatch):
    import runpy

    _, checkout, _, revision = prepare
    verify = runpy.run_path(str(SCRIPT))["verify_worker"]
    calls = []

    actual_run = subprocess.run

    def run(argv, **kwargs):
        if argv[0] == "git":
            return actual_run(argv, **kwargs)
        assert kwargs["check"] is True
        assert Path(argv[-2]) == checkout / "harness/target_updates.py"
        assert argv[-1] == "check"
        calls.append(argv)
        raise subprocess.CalledProcessError(1, argv)

    # Git's check_output also uses subprocess.run. Only replace the host
    # updater invocation, leaving Git's measured-tree verification intact.
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        verify(checkout, revision)
    assert len(calls) == 1
    (checkout / "application").write_text("changed")
    with pytest.raises(ValueError, match="differs from reviewed commit"):
        verify(checkout, revision)
    assert len(calls) == 1
