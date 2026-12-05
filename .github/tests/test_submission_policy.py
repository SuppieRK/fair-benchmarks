"""Verify that the review guards reject changes that HTTP probes cannot distinguish."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from harness.automation import REQUIRED_JAVA_METHODS, check_required_methods
from harness.process_policy import (
    check_session,
    check_stopped_files,
    check_writers,
    snapshot_fixtures,
)
from harness.submission import (
    check_compiled_classes,
    check_java_source,
    check_metadata,
    check_pom,
    check_python_source,
    check_submission,
)


def test_python_submission_layout_checks_manifest_metadata_and_files(tmp_path):
    (tmp_path / "requirements.txt").touch()
    (tmp_path / "app.py").write_text('import os\nport = os.environ["PORT"]\n')
    (tmp_path / "metadata.yaml").write_text("repository: https://example.com/adapter\n")
    check_submission(tmp_path, "python")
    (tmp_path / "answer-cache.bin").touch()
    with pytest.raises(ValueError, match="Unexpected submission file"):
        check_submission(tmp_path, "python")
    (tmp_path / "metadata.yaml").write_text("website: file:///tmp/site\n")
    with pytest.raises(ValueError, match=r"public HTTP\(S\) URL"):
        check_metadata(tmp_path / "metadata.yaml")


def test_adapter_pom_cannot_override_the_build(tmp_path):
    file = tmp_path / "pom.xml"
    sample = Path("java/shoostr/pom.xml").read_text()
    file.write_text(sample)
    check_pom(file, "shoostr")
    file.write_text(sample.replace("</project>", "<build><plugins /></build></project>"))
    with pytest.raises(ValueError, match="Unexpected project shape"):
        check_pom(file, "shoostr")


def test_environment_checks_and_java_reviewer_warnings(tmp_path, capsys, monkeypatch):
    java = tmp_path / "Main.java"
    java.write_text(
        'package bench.adapter;\nSystem.getenv("PORT");\nRuntime.getRuntime().exec("worker");'
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    check_java_source(java)
    assert "::warning file=Main.java,line=3::Review Java call" in capsys.readouterr().out
    java.write_text("package bench.adapter;\nSystem.getenv().get(variable);")
    with pytest.raises(ValueError, match="dynamic lookup"):
        check_java_source(java)
    python = tmp_path / "app.py"
    python.write_text('import os\nport = os.environ.get("PORT")\n')
    check_python_source(python)
    python.write_text('import os\nport = os.getenv("CI")\n')
    with pytest.raises(ValueError, match="CI"):
        check_python_source(python)


@pytest.mark.parametrize(
    "source",
    [
        "package bench.workload; // package bench.adapter;",
        "/* package bench.adapter; */ package bench.workload;",
        r"// \u000apackage bench.workload; /*" + "\npackage bench.adapter;\n/* */",
    ],
)
def test_adapter_source_cannot_claim_shared_workload_package(tmp_path, source):
    java = tmp_path / "Injected.java"
    java.write_text("/* A regular license comment. */\npackage bench.adapter.helper;\n")
    check_java_source(java)
    java.write_text(source)
    with pytest.raises(ValueError, match="must declare package bench.adapter"):
        check_java_source(java)


def test_class_shadowing_is_rejected(tmp_path):
    package = tmp_path / "bench/adapter"
    package.mkdir(parents=True)
    (package / "Main.class").touch()
    check_compiled_classes(tmp_path)
    (tmp_path / "Server.class").touch()
    with pytest.raises(ValueError, match="outside bench.adapter"):
        check_compiled_classes(tmp_path)


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="Requires Linux procfs")
def test_open_writer_outside_the_run_directory_is_rejected(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    process = tmp_path / "process"
    (process / "fd").mkdir(parents=True)
    (process / "fdinfo").mkdir()
    (process / "fdinfo/7").write_text("flags:\t0100001\n")
    (tmp_path / "forbidden").touch()
    (process / "fd/7").symlink_to(tmp_path / "forbidden")
    with pytest.raises(ValueError, match="writable file outside"):
        check_writers(process, (allowed,))


def test_closed_writes_to_fixture_or_home_are_rejected(tmp_path):
    home, fixtures = tmp_path / "home", tmp_path / "fixtures"
    home.mkdir()
    fixtures.mkdir()
    file = fixtures / "catalog.json"
    file.write_text("original")
    snapshot = snapshot_fixtures(fixtures)
    check_stopped_files(home, fixtures, snapshot)
    file.write_text("modified")
    with pytest.raises(ValueError, match="modified read-only fixtures: catalog.json"):
        check_stopped_files(home, fixtures, snapshot)
    file.write_text("original")
    (home / ".marker").touch()
    with pytest.raises(ValueError, match="HOME must remain an empty directory"):
        check_stopped_files(home, fixtures, snapshot)


@pytest.mark.skipif(not hasattr(os, "getsid"), reason="Requires Linux process sessions")
def test_session_check_finds_worker_in_a_different_process_group():
    command = (
        "import os, subprocess, sys; "
        "worker = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], "
        "process_group=0); "
        "print(worker.pid, flush=True); sys.stdin.readline(); worker.terminate(); worker.wait()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", command],
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as server:
        try:
            worker = int(server.stdout.readline())
            assert os.getpgid(worker) != server.pid
            with pytest.raises(ValueError, match=f"contains other processes: {worker}"):
                check_session(server.pid)
        finally:
            server.stdin.close()
        assert server.wait(timeout=10) == 0


def test_jacoco_requires_every_shared_method(tmp_path):
    report = tmp_path / "jacoco.xml"
    classes = [
        f'<class name="{klass}">'
        + "".join(
            f'<method name="{method}"><counter type="INSTRUCTION" covered="1"/></method>'
            for method in methods
        )
        + "</class>"
        for klass, methods in REQUIRED_JAVA_METHODS.items()
    ]
    report.write_text(f"<report><package>{''.join(classes)}</package></report>")
    check_required_methods(report)
    report.write_text(f"<report><package>{''.join(classes[1:])}</package></report>")
    with pytest.raises(ValueError, match="Workloads"):
        check_required_methods(report)
