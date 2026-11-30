"""Verify that the review guards reject changes that HTTP probes cannot distinguish."""

from pathlib import Path

import pytest

from harness.automation import REQUIRED_JAVA_METHODS, check_required_methods
from harness.process_policy import check_writers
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


def test_environment_checks_and_java_reviewer_warnings(tmp_path, capsys):
    java = tmp_path / "Main.java"
    java.write_text('System.getenv("PORT");\nRuntime.getRuntime().exec("worker");')
    check_java_source(java)
    assert "Review Java call" in capsys.readouterr().out
    java.write_text("System.getenv().get(variable);")
    with pytest.raises(ValueError, match="dynamic lookup"):
        check_java_source(java)
    python = tmp_path / "app.py"
    python.write_text('import os\nport = os.getenv("CI")\n')
    with pytest.raises(ValueError, match="CI"):
        check_python_source(python)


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
