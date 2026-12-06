"""Reconcile private JUnit reports and syscall observations before accepting target phases."""

import hashlib
import re
import subprocess
from functools import lru_cache
from xml.etree import ElementTree as ET

from harness.runtime import ROOT
from harness.verify import check_suite_name

FULL = "conformance/results.xml"
AUDIT = "download-audit/results.xml"
LEDGER = "download-audit/file-reads.tsv"
DOCUMENTS = {FULL, AUDIT, LEDGER}
CASE_LIST = "harness/conformance/cases.txt"
JAVA_STORAGE = {
    ("harness.conformance.test_upload", "test_interrupted_java_copy_can_retry_on_fresh_process"),
    (
        "harness.conformance.test_upload",
        "test_failed_java_input_close_and_spool_cleanup_leave_the_original_error",
    ),
}


def read_case_list(text):
    cases = set()
    module = None
    for line in text.splitlines():
        if line.startswith(" ") and module:
            cases.add((module, line[1:]))
        elif line.startswith("harness.conformance."):
            module = line
        else:
            raise ValueError("Invalid measured conformance case list")
    return cases


@lru_cache(maxsize=32)
def measured_cases(revision):
    return read_case_list(
        subprocess.check_output(["git", "show", f"{revision}:{CASE_LIST}"], cwd=ROOT, text=True)
    )


def checked_suite(raw, name, expected, allowed_skips):
    # The producer emits a single flat pytest suite. Never need entity declarations for evidence.
    if len(raw) > 1024**2 or b"\x00" in raw or b"<!" in raw:
        return None
    root = ET.fromstring(raw.decode("utf-8"))
    if root.tag != "testsuites" or len(root) != 1:
        return None
    suite = root[0]
    if suite.tag != "testsuite" or suite.get("name") != name:
        return None
    counts = {
        "tests": str(len(expected)),
        "failures": "0",
        "errors": "0",
        "skipped": str(len(allowed_skips)),
    }
    if any(suite.get(key) != value for key, value in counts.items()):
        return None
    cases = suite.findall("testcase")
    if len(cases) != len(expected):
        return None
    observed = set()
    for case in cases:
        key = case.get("classname"), case.get("name")
        if [child.tag for child in case] != (["skipped"] if key in allowed_skips else []):
            return None
        observed.add(key)
    return suite if observed == expected else None


def verified_reads(raw):
    rows = raw.decode("ascii").splitlines()
    if len(rows) != 5:
        return False
    # The created-later file is read twice, replaced, and read again. The startup
    # file is read before and after replacement. Each observation uses fresh tracer lines.
    previous = -1
    names = []
    for row, minimum in zip(rows, (66661, 66661, 66661, 15013, 15013), strict=True):
        match = re.fullmatch(r"(dl-[0-9a-f]{20}\.bin)\t([0-9]+)\t([0-9]+)", row)
        if not match or int(match[2]) <= previous or int(match[3]) < minimum:
            return False
        previous = int(match[2])
        names.append(match[1])
    return names[:3] == [names[0]] * 3 and names[3:] == [names[3]] * 2 and names[0] != names[3]


def verified_checks(documents, cycle, cases):
    skips = JAVA_STORAGE if cycle["language"] == "python" else set()
    downloads = {case for case in cases if case[0] == "harness.conformance.test_download"}
    try:
        full = checked_suite(
            documents[FULL], check_suite_name(cycle, "full-conformance"), cases, skips
        )
        audit = checked_suite(
            documents[AUDIT], check_suite_name(cycle, "download-audit"), downloads, set()
        )
        if full is None or audit is None:
            return False
        ledger = documents[LEDGER]
        hashes = audit.findall("properties/property[@name='file_reads_sha256']")
        return (
            len(hashes) == 1
            and hashes[0].get("value") == hashlib.sha256(ledger).hexdigest()
            and verified_reads(ledger)
        )
    except ET.ParseError, KeyError, ValueError:
        return False
