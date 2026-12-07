"""Exercise the reports produced for contributor verification and Java coverage."""

import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from harness import verify
from harness.runtime import ROOT


def test_nested_java_source_coverage_is_merged(tmp_path):
    report = tmp_path / "reports" / "coverage-x" / "java" / "example"
    report.mkdir(parents=True)
    root = ET.Element("report")
    expected = []
    for package, module in (("adapter/nested", "example"), ("workload/feature", "common")):
        path = Path("java", module, "src/main/java/bench", package, "Nested.java")
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).touch()
        expected.append(str(path))
        pkg = ET.SubElement(root, "package", name=f"bench/{package}")
        file = ET.SubElement(pkg, "sourcefile", name="Nested.java")
        ET.SubElement(file, "line", nr="1", ci="1")
    ET.ElementTree(root).write(report / "jacoco.xml")
    subprocess.run(
        [sys.executable, ROOT / ".github/scripts/sonar-coverage.py", tmp_path / "reports"],
        check=True,
        cwd=tmp_path,
    )
    assert sorted(
        e.get("path") for e in ET.parse(tmp_path / "reports/sonar.xml").iter("file")
    ) == sorted(expected)


@pytest.mark.parametrize(
    ("names", "postflight", "audit"),
    [
        (("health",), False, False),
        (("upload",), False, False),
        (("download",), False, True),
        (("startup", "health", "json"), False, False),
        (("startup", *verify.SCENARIOS), True, True),
    ],
)
def test_review_checks_selected_scenarios(monkeypatch, tmp_path, names, postflight, audit):
    adapter = SimpleNamespace(prepare=lambda _: None, language="java", name="example")
    monkeypatch.setattr(verify, "source_hashes", lambda *_: None)

    @contextmanager
    def running():
        yield

    target = SimpleNamespace(running=running, trace=True)
    monkeypatch.setattr(verify, "verification_target", lambda *_, **kw: target)
    calls = []

    def record(selected, **kw):
        calls.append(tuple(selected))
        return 0

    monkeypatch.setattr(verify, "run_checks", record)
    assert verify.verify_adapter(adapter, names, tmp_path, review=True) == 0
    assert calls == [(*names, "postflight") if postflight else names] + (
        [("download",)] if audit else []
    )


def test_failed_full_postflight_appears_in_junit(tmp_path):
    # A missing signing key makes the real postflight fail before any traffic.
    target = SimpleNamespace(context=tmp_path, fixtures=tmp_path)
    assert verify.run_checks(("postflight",), target=target, report=True) == 1
    results = ET.parse(tmp_path / "results.xml")
    assert len(results.findall(".//testcase/failure")) == 1
    assert "signing-key" in results.find(".//testcase/failure").text
