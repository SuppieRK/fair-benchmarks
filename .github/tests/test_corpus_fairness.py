"""Public measurement profiles and phase-specific fixtures."""

import json

from harness.http_templates import TEMPLATES, json_templates
from harness.peak_http import HttpFixtures
from harness.peak_messages import webhook_counts


def test_each_json_block_has_unique_sizes_and_the_fixed_average(tmp_path):
    directory = tmp_path / "events"
    json_templates(directory, "01" * 16)
    rows = (directory / "corpus.tsv").read_bytes().splitlines()
    assert len(rows) == TEMPLATES
    for start in range(0, TEMPLATES, 8):
        pairs = [row.split(b"\t") for row in rows[start : start + 8]]
        sizes = [len(body) for body, _ in pairs]
        assert len(set(sizes)) == 8
        assert sum(sizes) == 5490 * 8
        for body, answer in pairs:
            events = json.loads(body)["events"]
            assert json.loads(answer)["idSum"] == sum(event["id"] for event in events)


def test_catalog_warms_a_different_set_of_queries(tmp_path):
    (tmp_path / "evidence").mkdir()
    driver = HttpFixtures("catalog", tmp_path, "01" * 16)

    def queries(phase):
        requests, _, _ = driver.arguments(tmp_path / phase, None)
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
