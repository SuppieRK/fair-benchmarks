"""Protect the confirmation rule and typed JSON correlation across workers."""

import json
from contextlib import nullcontext
from types import SimpleNamespace

from harness import peak
from harness.peak import classify, search, sharded_events


def test_search_confirms_both_sides_of_the_boundary():
    def measure(rate, attempt):
        if attempt == 1:
            verdict = "unattributed_miss"
        else:
            verdict = "pass" if rate <= 2000 else "target_limit"
        return {"verdict": verdict, "goodput": rate - attempt}

    assert search((1000, 2000, 3000, 4000), measure) == {
        "status": "confirmed",
        "highest_passing": {"offered_rate": 2000, "goodput": 1997.5},
        "next_failing_rate": 3000,
    }


def test_search_does_not_call_a_generator_limit_a_target_failure():
    result = search((1000, 2000), lambda *_: {"verdict": "generator_limited", "goodput": 900})
    assert result["status"] == "inconclusive"
    assert result["highest_passing"] is None


def test_peak_uses_the_injected_target_endpoint(tmp_path, monkeypatch):
    class Session:
        def running(self, scenario):
            assert scenario == "health"
            return nullcontext("http://target.example:8080")

    class Windows:
        version = "zrk 3.0.5"
        seed = "0" * 32
        threads = 1

        def __init__(self, _config, _connections):
            pass

        def run(self, target, endpoint, _path, rate, _seconds):
            assert isinstance(target, Session)
            assert endpoint == "http://target.example:8080"
            return {"verdict": "pass" if rate < 20 else "target_limit", "goodput": rate}

    monkeypatch.setattr(peak, "ZrkWindows", Windows)
    config = SimpleNamespace(
        scenario="health",
        target_cpus=(0,),
        load_cpus=(0,),
        rates=(10, 20),
        connections=None,
        seconds=4,
        p95_ms=10,
    )
    adapter = SimpleNamespace(language="python", name="aiohttp")

    def factory(selected_adapter, workspace, cpus, *, load_cpus):
        assert (selected_adapter, workspace, cpus, load_cpus) == (adapter, tmp_path, (0,), (0,))
        return Session()

    assert peak.measure_peak(adapter, config, tmp_path, session_factory=factory) == 0
    outcome = json.loads((tmp_path / "evidence/boundary.json").read_text())
    assert outcome["next_failing_rate"] == 20


def test_completion_shortfall_fails_even_with_a_fast_latency_percentile():
    window = {
        "wrong": 0,
        "correct": 999,
        "reported_completions": 999,
        "generator_busy": 0.1,
        "verification_thread_share": 0.1,
        "p95_ms": 1,
        "target_busy": 0.97,
        "planned": 2000,
    }
    assert classify(window, 10) == "target_limit"


def test_json_shards_have_disjoint_receipts_and_the_same_mean_payload(tmp_path):
    shards = tmp_path / "shards"
    sharded_events(shards, "0123456789abcdef0123456789abcdef", 256, 2)
    receipts = set()
    for path in sorted(shards.glob("*.tsv")):
        rows = [line.split(b"\t") for line in path.read_bytes().splitlines()]
        assert len(rows) == 256
        assert sum(len(body) for body, _ in rows) == 256 * 5490
        for body, receipt in rows:
            key = json.loads(receipt)["idSum"]
            assert key not in receipts
            assert key == sum(event["id"] for event in json.loads(body)["events"])
            receipts.add(key)
