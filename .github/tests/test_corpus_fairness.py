"""Public measurement profiles and phase-specific fixtures."""

import json

from harness.peak import sharded_events
from harness.peak_http import HttpFixtures
from harness.peak_messages import webhook_counts


def test_each_json_block_has_unique_sizes_and_the_fixed_average(tmp_path):
    sharded_events(tmp_path / "events", "01" * 16, [1024])
    rows = (tmp_path / "events/1.tsv").read_bytes().splitlines()
    receipts = [json.loads(row.split(b"\t")[1])["idSum"] for row in rows]
    assert len(set(receipts)) == 1024
    for start in range(0, 1024, 256):
        sizes = [len(row.split(b"\t")[0]) for row in rows[start : start + 256]]
        assert len(set(sizes)) == 256
        assert sum(sizes) == 5490 * 256


def test_catalog_warms_a_different_set_of_queries(tmp_path):
    (tmp_path / "evidence").mkdir()
    driver = HttpFixtures("catalog", tmp_path, "01" * 16)

    def queries(phase):
        requests, _, _ = driver.arguments(tmp_path / phase, None, 100, 4, 2)
        return set(requests.read_text().splitlines())

    warm = queries("warmup-probe-1")
    measured = queries("measurement-1")
    assert len(warm) == 256
    assert len(measured) == 1024
    assert warm.isdisjoint(measured)
    assert queries("probe-1") == measured


def test_webhook_p95_pools_credited_responses():
    ids = list(range(100))
    expected = {i: ("200" if i < 98 else "403", {}) for i in ids}
    terminals = {i: ((1 if i < 98 else 100) * 10**6, "correct", 1) for i in ids}
    _, groups, p95 = webhook_counts(expected, dict.fromkeys(ids, 0), terminals, 10**9)
    assert p95 == 1
    assert groups["invalid"]["latency_ms"]["p95"] == 100
