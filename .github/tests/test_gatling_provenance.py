import hashlib
import subprocess

import pytest
from publication_fixture import RUN, SERVER, qualify_snapshot
from test_cycle_publication import publish_cycle

from harness.benchmark_identity import measured_gatling_sources
from harness.scoring import snapshot_scores


def test_gatling_sources_come_from_the_measured_commit(tmp_path):
    project = tmp_path / "harness/gatling"
    project.mkdir(parents=True)
    (project / "pom.xml").write_bytes(b"measured POM\r\n")
    resource = project / "src/main/resources/logback.xml"
    resource.parent.mkdir(parents=True)
    resource.write_bytes(b"measured resource")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "core.autocrlf=false", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Tester",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "measured",
        ],
        cwd=tmp_path,
        check=True,
    )
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True
    ).strip()
    resource.unlink()
    assert measured_gatling_sources(revision, root=tmp_path) == {
        "pom.xml": hashlib.sha256(b"measured POM\r\n").hexdigest(),
        "src/main/resources/logback.xml": hashlib.sha256(b"measured resource").hexdigest(),
    }


@pytest.mark.usefixtures("synthetic_zrk_pins")
@pytest.mark.parametrize("changed", ["classes", "sources"])
def test_consistently_incomplete_generator_manifest_cannot_rank(tmp_path, monkeypatch, changed):
    def edit(_number, scenario, entries, prefix):
        if scenario in ("webhook", "websocket"):
            build = entries[prefix + "generator.json"]["build"]
            if changed == "classes":
                del build["classes"]["bench/runner/WebhookSimulation.class"]
            else:
                build["sources"]["pom.xml"] = "0" * 64

    monkeypatch.setitem(RUN, "target_contract_version", 6)
    snapshot = publish_cycle(tmp_path, monkeypatch, contract=6, edit=edit)
    result = snapshot["scenarios"]["webhook"]["adapters"][SERVER]
    assert all(row["status"] == "generator_build_unverified" for row in result["launches"])
    assert not result["eligible_windows"]
    qualify_snapshot(snapshot)
    assert not snapshot_scores(snapshot)
