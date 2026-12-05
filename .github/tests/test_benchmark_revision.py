"""Exercise the freeze boundaries and the failure cases that guard publication."""

import io
import tarfile

import pytest

from harness import benchmark_identity
from harness.evidence_audit import audit_evidence
from harness.reference_path import reference_server, sample_reference
from harness.target_contract import check_contract


def test_hosting_edits_preserve_measurement_identity(monkeypatch):
    objects = {
        "harness/peak.py": "a",
        "harness/target_contract.py": "b",
        "harness/remote_target.py": "c",
        "harness/scaleway_target.py": "d",
        "harness/publication.py": "e",
    }

    def tree(*_args, **_kwargs):
        return b"".join(
            f"100644 blob {digest}\t{name}\0".encode() for name, digest in objects.items()
        )

    monkeypatch.setattr(benchmark_identity.subprocess, "check_output", tree)
    original = benchmark_identity.measurement_revision("HEAD")
    for file in (
        "harness/remote_target.py",
        "harness/scaleway_target.py",
        "harness/publication.py",
    ):
        objects[file] = "changed"
    assert benchmark_identity.measurement_revision("HEAD") == original
    objects["harness/target_contract.py"] = "changed"
    assert benchmark_identity.measurement_revision("HEAD") != original


def test_rejects_an_incompatible_target_before_workload():
    check_contract({"contract_version": 1})
    for version in (None, True, 2):
        with pytest.raises(ValueError, match="Incompatible benchmark target session contract"):
            check_contract({"contract_version": version})


def test_reference_endpoint_samples_the_public_http_contract():
    with reference_server(0) as port:
        samples = sample_reference(f"http://127.0.0.1:{port}")
    assert set(samples) == {"small", "bulk"}
    assert all(len(values) == 5 and min(values) > 0 for values in samples.values())


def test_audit_recurses_into_partial_nested_archives(tmp_path):
    payload = b"private synthetic marker"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo("test.json")
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
    outer = tmp_path / "outer.tar.gz"
    nested = buffer.getvalue()
    with tarfile.open(outer, "w:gz") as archive:
        member = tarfile.TarInfo("remote-target.tar.gz.partial")
        member.size = len(nested)
        archive.addfile(member, io.BytesIO(nested))
    with pytest.raises(ValueError, match="private connection information"):
        audit_evidence(outer, (payload,))
