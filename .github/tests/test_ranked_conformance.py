"""Contract six requires the control and candidate's actual on-target check results."""

import gzip
import hashlib
import json
from xml.etree import ElementTree as ET

import pytest
from publication_fixture import RUN, SERVER, cycle_artifacts, packed, unpack

from harness import publish_results
from harness.publication import build_snapshot


def invalidate_proof(target, flaw):
    if flaw == "no reports":
        for key in (
            "conformance/results.xml",
            "download-audit/results.xml",
            "download-audit/file-reads.tsv",
        ):
            target.pop(key, None)
        return
    if flaw == "audit without ledger binding":
        path = "download-audit/results.xml"
        root = ET.fromstring(target[path])
        root.find(".//property").set("value", "0" * 64)
        target[path] = ET.tostring(root)
        return
    if flaw in ("missing read", "short read", "replayed read"):
        path = "download-audit/file-reads.tsv"
        rows = target[path].splitlines()
        if flaw == "short read":
            rows[0] = rows[0].rsplit(b"\t", 1)[0] + b"\t1"
        elif flaw == "missing read":
            rows.pop()
        else:
            rows[1] = rows[0]
        target[path] = b"\n".join(rows) + b"\n"
        # Even a ledger with a matching report hash must contain five distinct, sufficient reads.
        audit = ET.fromstring(target["download-audit/results.xml"])
        audit.find(".//property").set("value", hashlib.sha256(target[path]).hexdigest())
        target["download-audit/results.xml"] = ET.tostring(audit)
        return
    path = "conformance/results.xml"
    root = ET.fromstring(target[path])
    suite = root.find("testsuite")
    first = suite.find("testcase")
    if flaw == "failed case":
        ET.SubElement(first, "failure")
    elif flaw == "invented skip":
        ET.SubElement(first, "skipped")
    elif flaw == "wrong roster":
        first.set("name", "replacement")
    elif flaw == "other launch":
        suite.set("name", "from-another-launch")
    target[path] = ET.tostring(root)


@pytest.mark.usefixtures("synthetic_zrk_pins")
@pytest.mark.parametrize(
    ("launch", "flaw"),
    [
        (0, "no reports"),
        (1, "failed case"),
        (0, "invented skip"),
        (1, "wrong roster"),
        (1, "audit without ledger binding"),
        (1, "other launch"),
        (0, "short read"),
        (1, "missing read"),
        (0, "replayed read"),
    ],
)
def test_phase_status_cannot_replace_launch_evidence(tmp_path, launch, flaw):
    def edit(i, key, entries, prefix):
        if i == launch and key == "health":
            target = unpack(entries["remote-target.tar.gz"])
            invalidate_proof(target, flaw)
            entries["remote-target.tar.gz"] = packed(target)

    cycle_artifacts(tmp_path, contract=6, through=1, edit=edit)
    publish_results.restore_checkpoints(tmp_path, 2)
    release = tmp_path / "release"
    build_snapshot(tmp_path, release, {**RUN, "target_contract_version": 6})
    health = json.loads((release / "snapshot.json").read_text())["scenarios"]["health"]
    if launch == 0:
        assert health["anchor"]["before"]["status"] == "cycle_evidence_unverified"
        assert health["adapters"][SERVER]["launches"][0]["status"] == "measured"
    else:
        assert health["adapters"][SERVER]["launches"][0]["status"] == "cycle_evidence_unverified"
        assert health["anchor"]["before"]["status"] == "measured"
    if flaw == "other launch":
        assert b"private-target-name" not in (release / "snapshot.json").read_bytes()
        for asset in release.glob("*.tar.gz"):
            contents = gzip.decompress(asset.read_bytes())
            assert b"private-target-name" not in contents
            assert b"file-reads.tsv" not in contents


def test_contract_roster_matches_the_full_pytest_collection():
    from harness.conformance_evidence import CASE_LIST, read_case_list
    from harness.runtime import ROOT
    from harness.verify import SCENARIOS, SPEC, SUITE

    class Collection:
        def pytest_collection_finish(self, session):
            self.cases = [(item.module.__name__, item.name) for item in session.items]

    collection = Collection()
    order = ("startup", *SCENARIOS, "postflight")
    args = ["-q", "--collect-only", f"--rootdir={ROOT}", "-p", "no:cacheprovider"]
    args.extend(str(SUITE / SPEC.get(name, f"test_{name}.py")) for name in order)
    assert pytest.main(args, plugins=[collection]) == 0
    expected = read_case_list((ROOT / CASE_LIST).read_text())
    assert len(collection.cases) == len(expected)
    assert set(collection.cases) == expected
